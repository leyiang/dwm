/*
 * dwmcomp - Minimal X11 compositor with atomic Map/Resize/Unmap presentation.
 *
 * Build:
 *   cc -O2 -Wall -Wextra -o tools/dwmcomp tools/dwmcomp.c \
 *      -lXcomposite -lXdamage -lXfixes -lXrender -lXrandr -lXext -lX11
 */

#define _POSIX_C_SOURCE 200809L

#include <errno.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/select.h>
#include <time.h>
#include <unistd.h>

#include <X11/Xatom.h>
#include <X11/Xlib.h>
#include <X11/Xutil.h>
#include <X11/extensions/Xcomposite.h>
#include <X11/extensions/Xdamage.h>
#include <X11/extensions/Xfixes.h>
#include <X11/extensions/Xrandr.h>
#include <X11/extensions/Xrender.h>
#include <X11/extensions/shape.h>

#define FREEZE_TIMEOUT_MS       200
#define RESIZE_TIMEOUT_MS       140
#define SHRINK_COALESCE_MS      16
#define UNMAP_COALESCE_MS       35
#define MAX_PULSE_RECTS         8192

enum {
	FOCUS_PULSE_PATTERN_STRIPES = 0,
	FOCUS_PULSE_PATTERN_GRID = 1,
};

typedef struct {
	int active;
	int pending_start;
	unsigned long seq;
	Window win;
	XRenderColor color;
	unsigned int duration_ms;
	unsigned int frame_ms;
	double opacity;
	unsigned int enable_fake_opacity;
	unsigned int pattern;
	unsigned int step;
	unsigned int lines;
	unsigned int line_height;
	long long start_ms;
	long long next_frame_ms;
} FocusPulse;

typedef struct CompWin CompWin;
struct CompWin {
	Window id;
	XWindowAttributes a;
	int mapped;
	int argb;
	int opaque_full;
	int shaped;
	int is_desktop;
	int damaged;
	int draw_in_pass;
	Pixmap pixmap;
	Picture picture;
	Damage damage;
	XserverRegion bounding_reg;
	XserverRegion vis_reg;
	int bounding_valid;
	int waiting_paint;
	int damage_count;
	long long freeze_start_ms;
	long long wait_deadline_ms;
	CompWin *prev;
	CompWin *next;
};

static Display *dpy;
static int scr;
static Window root;
static Window overlay;
static Window cm_win = None;
static int sw, sh, root_depth;
static XRenderPictFormat *root_fmt;
static Pixmap back_pixmap;
static Picture back_pic;
static Picture overlay_pic;
static Picture root_tile = None;
static Atom atom_xrootpmap;
static Atom atom_esetroot;
static Atom atom_dwmcomp;
static Atom atom_cm_selection;
static Atom atom_focus_pulse;
static Atom atom_wm_window_type;
static Atom atom_wm_window_type_desktop;
static Atom atom_wm_opaque_region;
static FocusPulse focus_pulse = {0};
static XRectangle pulse_rects[MAX_PULSE_RECTS];

static int damage_event_base, shape_event_base;
static CompWin *win_head = NULL; /* bottom */
static CompWin *win_tail = NULL; /* top */
static int dirty = 1;
static int dirty_full = 1;
static int dirty_reg_nonempty = 0;
static int structural_dirty = 1;
static XserverRegion dirty_reg = None;
static XserverRegion paint_reg = None;
static XserverRegion remain_reg = None;
static XserverRegion scratch_reg = None;
static XserverRegion screen_reg = None;
static long long coalesce_until_ms = 0;
static long long min_damage_interval_us = 0;
static long long last_damage_paint_us = 0;
static double detected_refresh_hz = 0.0;
static int disable_pacing = 0;
static volatile sig_atomic_t running = 1;
static volatile sig_atomic_t stats_dump_requested = 0;
static int verbose = 0;
static int print_stats_on_exit = 0;

typedef struct {
	unsigned long long damage_events;
	unsigned long long offscreen_damage;
	unsigned long long paint_calls;
	unsigned long long paint_actual;
	unsigned long long paint_fast;
	unsigned long long paint_general;
	unsigned long long paint_skipped;
	unsigned long long grab_count;
	unsigned long long grab_aborts;
	unsigned long long composite_ops;
	unsigned long long unredirect_entries;
} CompStats;

static CompStats stats = {0};

static long long
now_us(void)
{
	struct timespec ts;
	clock_gettime(CLOCK_MONOTONIC, &ts);
	return (long long)ts.tv_sec * 1000000LL + ts.tv_nsec / 1000LL;
}

static long long
now_ms(void)
{
	return now_us() / 1000LL;
}

static void
detect_refresh_pacing(void)
{
	detected_refresh_hz = 0.0;
	min_damage_interval_us = 0;
	if (disable_pacing)
		return;

	int rr_ev, rr_err;
	if (!XRRQueryExtension(dpy, &rr_ev, &rr_err))
		return;

	XRRScreenResources *res = XRRGetScreenResourcesCurrent(dpy, root);
	if (!res)
		return;

	double best_hz = 0.0;
	for (int i = 0; i < res->ncrtc; i++) {
		XRRCrtcInfo *crtc = XRRGetCrtcInfo(dpy, res, res->crtcs[i]);
		if (!crtc)
			continue;
		if (crtc->mode != None && crtc->width > 0 && crtc->height > 0) {
			for (int j = 0; j < res->nmode; j++) {
				if (res->modes[j].id == crtc->mode) {
					XRRModeInfo *m = &res->modes[j];
					if (m->hTotal > 0 && m->vTotal > 0 && m->dotClock > 0) {
						double hz = (double)m->dotClock /
						            ((double)m->hTotal * (double)m->vTotal);
						if (hz > best_hz)
							best_hz = hz;
					}
					break;
				}
			}
		}
		XRRFreeCrtcInfo(crtc);
	}
	XRRFreeScreenResources(res);

	if (best_hz >= 24.0 && best_hz <= 1000.0) {
		detected_refresh_hz = best_hz;
		/* Pace steady-state multi-window bursts to ~85% of one monitor frame so
		 * single-client VSync-locked streams are never delayed while >refresh_hz
		 * interleaved bursts coalesce into one composite. */
		min_damage_interval_us = (long long)((1000000.0 / best_hz) * 0.85);
		if (verbose) {
			fprintf(stderr, "dwmcomp: detected refresh=%.2fHz pace=%lldus\n",
			        detected_refresh_hz, min_damage_interval_us);
			fflush(stderr);
		}
	}
}

static void
on_signal(int sig)
{
	(void)sig;
	running = 0;
}

static void
on_usr1(int sig)
{
	(void)sig;
	stats_dump_requested = 1;
}

static void
dump_stats(void)
{
	fprintf(stderr,
	        "DWMCOMP_STATS {\"ts_ms\":%lld,\"refresh_hz\":%.2f,\"pace_us\":%lld,"
	        "\"damage_events\":%llu,"
	        "\"offscreen_damage\":%llu,\"paint_calls\":%llu,"
	        "\"paint_actual\":%llu,\"paint_fast\":%llu,"
	        "\"paint_general\":%llu,\"paint_skipped\":%llu,"
	        "\"grab_count\":%llu,\"grab_aborts\":%llu,"
	        "\"composite_ops\":%llu,\"unredirect_entries\":%llu}\n",
	        now_ms(), detected_refresh_hz, min_damage_interval_us,
	        stats.damage_events, stats.offscreen_damage,
	        stats.paint_calls, stats.paint_actual, stats.paint_fast,
	        stats.paint_general, stats.paint_skipped,
	        stats.grab_count, stats.grab_aborts,
	        stats.composite_ops, stats.unredirect_entries);
	fflush(stderr);
}

static int
xerror_ignore(Display *d, XErrorEvent *e)
{
	(void)d;
	(void)e;
	return 0;
}

static CompWin *
find_win(Window id)
{
	for (CompWin *w = win_head; w; w = w->next) {
		if (w->id == id)
			return w;
	}
	return NULL;
}

static int
win_on_screen(const CompWin *w)
{
	int bw = w->a.border_width;
	int x1 = w->a.x;
	int y1 = w->a.y;
	int x2 = x1 + w->a.width + 2 * bw;
	int y2 = y1 + w->a.height + 2 * bw;
	return w->a.width > 0 && w->a.height > 0 && x2 > 0 && y2 > 0 && x1 < sw && y1 < sh;
}

static int
is_normal_onscreen_win(const CompWin *w)
{
	return w && w->mapped && !w->a.override_redirect && !w->is_desktop &&
	       w->a.class == InputOutput &&
	       w->a.width > 1 && w->a.height > 1 && win_on_screen(w);
}

static void
update_win_desktop_type(CompWin *w)
{
	if (!w || w->a.class == InputOnly) {
		if (w)
			w->is_desktop = 0;
		return;
	}
	Atom actual_type;
	int actual_format;
	unsigned long nitems, bytes_after;
	unsigned char *data = NULL;
	int found = 0;
	if (XGetWindowProperty(dpy, w->id, atom_wm_window_type, 0, 16, False, XA_ATOM,
	                       &actual_type, &actual_format, &nitems, &bytes_after,
	                       &data) == Success && data) {
		if (actual_type == XA_ATOM && actual_format == 32) {
			Atom *atoms = (Atom *)data;
			for (unsigned long i = 0; i < nitems; i++) {
				if (atoms[i] == atom_wm_window_type_desktop) {
					found = 1;
					break;
				}
			}
		}
		XFree(data);
	}
	w->is_desktop = found;
}

static void
update_win_opaque(CompWin *w)
{
	if (!w || w->a.class == InputOnly) {
		if (w)
			w->opaque_full = 0;
		return;
	}
	if (!w->argb) {
		w->opaque_full = 1;
		return;
	}
	Atom actual_type;
	int actual_format;
	unsigned long nitems, bytes_after;
	unsigned char *data = NULL;
	int full = 0;
	if (XGetWindowProperty(dpy, w->id, atom_wm_opaque_region, 0, 64, False, XA_CARDINAL,
	                       &actual_type, &actual_format, &nitems, &bytes_after,
	                       &data) == Success && data) {
		if (actual_type == XA_CARDINAL && actual_format == 32 && nitems >= 4) {
			unsigned long *vals = (unsigned long *)data;
			for (unsigned long i = 0; i + 3 < nitems; i += 4) {
				long rx = (int)vals[i];
				long ry = (int)vals[i + 1];
				long rw = (int)vals[i + 2];
				long rh = (int)vals[i + 3];
				if (rw > 0 && rh > 0 &&
				    rx <= 0 && ry <= 0 &&
				    rx + rw >= w->a.width && ry + rh >= w->a.height) {
					full = 1;
					break;
				}
			}
		}
		XFree(data);
	}
	w->opaque_full = full;
}

static int
win_is_opaque(const CompWin *w)
{
	return w && (!w->argb || w->opaque_full);
}

static void
update_win_shaped(CompWin *w)
{
	if (!w || w->a.class == InputOnly) {
		if (w)
			w->shaped = 0;
		return;
	}
	int bshaped = 0, cshaped = 0;
	int bx, by, cx, cy;
	unsigned int bw, bh, cw, ch;
	if (XShapeQueryExtents(dpy, w->id, &bshaped, &bx, &by, &bw, &bh,
	                       &cshaped, &cx, &cy, &cw, &ch)) {
		w->shaped = bshaped ? 1 : 0;
	} else {
		w->shaped = 0;
	}
}

static void
mark_full_dirty(int is_structural)
{
	dirty = 1;
	dirty_full = 1;
	if (is_structural)
		structural_dirty = 1;
}

static void
mark_rect_dirty(int x, int y, int w, int h, int is_structural)
{
	if (is_structural)
		structural_dirty = 1;
	if (dirty_full) {
		dirty = 1;
		return;
	}
	if (w <= 0 || h <= 0)
		return;
	int x1 = x < 0 ? 0 : x;
	int y1 = y < 0 ? 0 : y;
	int x2 = x + w > sw ? sw : x + w;
	int y2 = y + h > sh ? sh : y + h;
	if (x2 <= x1 || y2 <= y1)
		return;
	if (dirty_reg == None || scratch_reg == None) {
		dirty = 1;
		dirty_full = 1;
		return;
	}
	XRectangle rect = {
		.x = (short)x1,
		.y = (short)y1,
		.width = (unsigned short)(x2 - x1),
		.height = (unsigned short)(y2 - y1)
	};
	XFixesSetRegion(dpy, scratch_reg, &rect, 1);
	XFixesUnionRegion(dpy, dirty_reg, dirty_reg, scratch_reg);
	dirty_reg_nonempty = 1;
	dirty = 1;
}

static void
mark_win_dirty(const CompWin *w, int is_structural)
{
	if (!w)
		return;
	int bw = w->a.border_width;
	mark_rect_dirty(w->a.x, w->a.y, w->a.width + 2 * bw, w->a.height + 2 * bw, is_structural);
}

static void
release_win_bounding(CompWin *w)
{
	if (w->bounding_reg != None) {
		XFixesDestroyRegion(dpy, w->bounding_reg);
		w->bounding_reg = None;
	}
	w->bounding_valid = 0;
}

static XserverRegion
ensure_win_bounding(CompWin *w)
{
	if (!w->bounding_valid) {
		if (w->bounding_reg != None)
			XFixesDestroyRegion(dpy, w->bounding_reg);
		w->bounding_reg = XFixesCreateRegionFromWindow(dpy, w->id, WindowRegionBounding);
		if (w->bounding_reg != None) {
			int bw = w->a.border_width;
			XFixesTranslateRegion(dpy, w->bounding_reg, w->a.x + bw, w->a.y + bw);
		}
		w->bounding_valid = 1;
	}
	return w->bounding_reg;
}

static int
count_other_normal_onscreen_wins(const CompWin *exclude)
{
	int n = 0;
	for (CompWin *w = win_head; w; w = w->next) {
		if (w != exclude && is_normal_onscreen_win(w))
			n++;
	}
	return n;
}

static Bool
match_win_damage(Display *d, XEvent *ev, XPointer arg)
{
	(void)d;
	Window target = *(Window *)arg;
	if (ev->type == damage_event_base + XDamageNotify) {
		XDamageNotifyEvent *dev = (XDamageNotifyEvent *)ev;
		return dev->drawable == target;
	}
	return False;
}

static void
drain_win_damage(CompWin *w)
{
	if (!w || w->damage == None)
		return;
	XDamageSubtract(dpy, w->damage, None, None);
	XSync(dpy, False);
	XEvent ev;
	Window wid = w->id;
	while (XCheckIfEvent(dpy, &ev, match_win_damage, (XPointer)&wid))
		XDamageSubtract(dpy, w->damage, None, None);
}

static void
release_win_pixmap(CompWin *w)
{
	if (w->picture != None) {
		XRenderFreePicture(dpy, w->picture);
		w->picture = None;
	}
	if (w->pixmap != None) {
		XFreePixmap(dpy, w->pixmap);
		w->pixmap = None;
	}
}

static void
release_win_damage(CompWin *w)
{
	if (w->damage != None) {
		XDamageDestroy(dpy, w->damage);
		w->damage = None;
	}
	w->damaged = 0;
}

static void
sync_win_damage(CompWin *w)
{
	if (!w || w->a.class == InputOnly)
		return;
	int want = (w->mapped && win_on_screen(w));
	if (want && w->damage == None) {
		w->damage = XDamageCreate(dpy, w->id, XDamageReportNonEmpty);
		XDamageSubtract(dpy, w->damage, None, None);
	} else if (!want && w->damage != None) {
		release_win_damage(w);
	}
}

static int
ensure_win_picture(CompWin *w)
{
	if (w->picture != None)
		return 1;
	if (!w->mapped || w->a.class == InputOnly)
		return 0;

	XRenderPictFormat *fmt = XRenderFindVisualFormat(dpy, w->a.visual);
	if (!fmt)
		return 0;

	Pixmap pm = XCompositeNameWindowPixmap(dpy, w->id);
	if (pm == None)
		return 0;

	XRenderPictureAttributes pa;
	pa.subwindow_mode = IncludeInferiors;
	Picture pic = XRenderCreatePicture(dpy, pm, fmt, CPSubwindowMode, &pa);
	if (pic == None) {
		XFreePixmap(dpy, pm);
		return 0;
	}

	w->pixmap = pm;
	w->picture = pic;
	w->argb = (fmt->type == PictTypeDirect && fmt->direct.alphaMask != 0);
	return 1;
}

/*
 * Check that a 32-bit ARGB window's offscreen pixmap has actually been painted
 * with non-transparent content across its full bounds (both center and bottom-right),
 * preventing premature unfreeze on transparent/uninitialized or partial-size frames.
 */
static int
win_pixmap_ready(CompWin *w)
{
	if (!w->argb)
		return 1;
	if (!ensure_win_picture(w) || w->pixmap == None)
		return 0;

	int bw = w->a.border_width;
	int pts[2][2] = {
		{ bw + w->a.width / 2, bw + w->a.height / 2 },
		{ bw + (w->a.width > 16 ? w->a.width - 8 : w->a.width / 2),
		  bw + (w->a.height > 16 ? w->a.height - 8 : w->a.height / 2) }
	};
	for (int i = 0; i < 2; i++) {
		XImage *img = XGetImage(dpy, w->pixmap, pts[i][0], pts[i][1], 1, 1, AllPlanes, ZPixmap);
		if (!img)
			return 0;
		unsigned long px = XGetPixel(img, 0, 0);
		XDestroyImage(img);
		if (((px >> 24) & 0xFFUL) == 0)
			return 0;
	}
	return 1;
}

static void
unlink_win(CompWin *w)
{
	if (w->prev)
		w->prev->next = w->next;
	else
		win_head = w->next;
	if (w->next)
		w->next->prev = w->prev;
	else
		win_tail = w->prev;
	w->prev = w->next = NULL;
}

static void
append_win_top(CompWin *w)
{
	w->prev = win_tail;
	w->next = NULL;
	if (win_tail)
		win_tail->next = w;
	else
		win_head = w;
	win_tail = w;
}

static void
insert_win_above(CompWin *w, Window above_id)
{
	unlink_win(w);
	if (above_id == None) {
		w->prev = NULL;
		w->next = win_head;
		if (win_head)
			win_head->prev = w;
		else
			win_tail = w;
		win_head = w;
		return;
	}
	CompWin *ref = find_win(above_id);
	if (!ref) {
		append_win_top(w);
		return;
	}
	w->prev = ref;
	w->next = ref->next;
	if (ref->next)
		ref->next->prev = w;
	else
		win_tail = w;
	ref->next = w;
}

static void
update_root_tile(void)
{
	if (root_tile != None) {
		XRenderFreePicture(dpy, root_tile);
		root_tile = None;
	}

	Atom props[2] = { atom_xrootpmap, atom_esetroot };
	Pixmap pm = None;

	for (int i = 0; i < 2; i++) {
		Atom actual_type;
		int actual_format;
		unsigned long nitems, bytes_after;
		unsigned char *data = NULL;
		if (XGetWindowProperty(dpy, root, props[i], 0, 1, False, XA_PIXMAP,
		                       &actual_type, &actual_format, &nitems, &bytes_after,
		                       &data) == Success && data) {
			if (actual_type == XA_PIXMAP && actual_format == 32 && nitems == 1)
				pm = *(Pixmap *)data;
			XFree(data);
			if (pm != None)
				break;
		}
	}

	if (pm != None) {
		XRenderPictureAttributes pa;
		pa.repeat = RepeatNormal;
		root_tile = XRenderCreatePicture(dpy, pm, root_fmt, CPRepeat, &pa);
	}
}

static CompWin *
add_win(Window id, int initial_scan)
{
	if (id == overlay || id == root || id == cm_win)
		return NULL;
	CompWin *existing = find_win(id);
	if (existing)
		return existing;

	XWindowAttributes wa;
	if (!XGetWindowAttributes(dpy, id, &wa))
		return NULL;

	CompWin *w = calloc(1, sizeof(CompWin));
	if (!w)
		return NULL;
	w->id = id;
	w->a = wa;
	w->mapped = (wa.map_state == IsViewable);
	update_win_desktop_type(w);
	if (wa.class != InputOnly) {
		XRenderPictFormat *fmt = XRenderFindVisualFormat(dpy, wa.visual);
		w->argb = (fmt && fmt->type == PictTypeDirect && fmt->direct.alphaMask != 0);
		update_win_opaque(w);
		update_win_shaped(w);
		XSelectInput(dpy, id, PropertyChangeMask);
		XShapeSelectInput(dpy, id, ShapeNotifyMask);
		sync_win_damage(w);
	}
	append_win_top(w);
	if (!initial_scan && w->mapped && w->a.class != InputOnly && win_on_screen(w))
		mark_win_dirty(w, 1);
	return w;
}

static void
maybe_coalesce_on_hide(const CompWin *w, const char *reason)
{
	if (!is_normal_onscreen_win(w))
		return;
	if (count_other_normal_onscreen_wins(w) <= 0)
		return;
	long long now = now_ms();
	long long target = now + UNMAP_COALESCE_MS;
	if (target > coalesce_until_ms)
		coalesce_until_ms = target;
	if (verbose) {
		fprintf(stderr, "dwmcomp: coalesce on %s win=0x%lx until=+35ms t=%lld\n",
		        reason, w->id, now);
		fflush(stderr);
	}
}

static void
cancel_focus_pulse(const char *reason)
{
	if (!focus_pulse.active)
		return;
	if (verbose) {
		fprintf(stderr, "dwmcomp: focus_pulse stop seq=%lu win=0x%lx reason=%s t=%lld\n",
		        focus_pulse.seq, focus_pulse.win, reason, now_ms());
		fflush(stderr);
	}
	CompWin *pw = find_win(focus_pulse.win);
	focus_pulse.active = 0;
	focus_pulse.pending_start = 0;
	focus_pulse.win = None;
	if (pw)
		mark_win_dirty(pw, 0);
	else
		mark_full_dirty(0);
}

static void
read_focus_pulse(void)
{
	Atom actual_type;
	int actual_format;
	unsigned long nitems, bytes_after;
	unsigned char *data = NULL;

	if (XGetWindowProperty(dpy, root, atom_focus_pulse, 0, 16, False, XA_CARDINAL,
	                       &actual_type, &actual_format, &nitems, &bytes_after,
	                       &data) != Success || !data) {
		cancel_focus_pulse("property-missing");
		return;
	}

	if (actual_type != XA_CARDINAL || actual_format != 32 || nitems < 11) {
		XFree(data);
		cancel_focus_pulse("property-invalid");
		return;
	}

	unsigned long *vals = (unsigned long *)data;
	unsigned long seq = vals[0];
	Window win = (Window)vals[1];
	unsigned long rgb = vals[2];
	unsigned int duration_ms = (unsigned int)vals[3];
	unsigned int frame_ms = (unsigned int)vals[4];
	double opacity = (double)vals[5] / 1000.0;
	unsigned int enable_fake_opacity = (unsigned int)vals[6];
	unsigned int pattern = (unsigned int)vals[7];
	unsigned int step = (unsigned int)vals[8];
	unsigned int lines = (unsigned int)vals[9];
	unsigned int line_height = (unsigned int)vals[10];
	XFree(data);

	if (win == None || duration_ms == 0 || frame_ms == 0 ||
	    (enable_fake_opacity && opacity <= 0.0)) {
		cancel_focus_pulse("property-disabled");
		return;
	}

	Window prev_win = focus_pulse.active ? focus_pulse.win : None;
	focus_pulse.active = 1;
	focus_pulse.pending_start = 1;
	focus_pulse.seq = seq;
	focus_pulse.win = win;
	focus_pulse.color.red = (unsigned short)(((rgb >> 16) & 0xFFUL) * 257UL);
	focus_pulse.color.green = (unsigned short)(((rgb >> 8) & 0xFFUL) * 257UL);
	focus_pulse.color.blue = (unsigned short)((rgb & 0xFFUL) * 257UL);
	focus_pulse.color.alpha = 0xFFFF;
	focus_pulse.duration_ms = duration_ms;
	focus_pulse.frame_ms = frame_ms;
	focus_pulse.opacity = opacity;
	focus_pulse.enable_fake_opacity = enable_fake_opacity;
	focus_pulse.pattern = pattern;
	focus_pulse.step = step;
	focus_pulse.lines = lines;
	focus_pulse.line_height = line_height;
	focus_pulse.start_ms = 0;
	focus_pulse.next_frame_ms = 0;
	if (prev_win != None && prev_win != win) {
		CompWin *old_pw = find_win(prev_win);
		if (old_pw)
			mark_win_dirty(old_pw, 0);
		else
			mark_full_dirty(0);
	}
	CompWin *pw = find_win(win);
	if (pw)
		mark_win_dirty(pw, 0);
	else
		mark_full_dirty(0);

	if (verbose) {
		fprintf(stderr,
		        "dwmcomp: focus_pulse queued seq=%lu win=0x%lx rgb=0x%06lx dur=%ums frame=%ums op=%.3f pat=%u lines=%u lh=%u t=%lld\n",
		        seq, win, rgb, duration_ms, frame_ms, opacity, pattern, lines, line_height, now_ms());
		fflush(stderr);
	}
}

static unsigned int
focus_pulse_resolve_grid_step(unsigned int span, unsigned int step, unsigned int lines)
{
	const unsigned int base_stripe_step = 8;
	unsigned int grid_step;

	if (step > 0) {
		grid_step = step;
	} else if (lines > 0) {
		unsigned int nlines = lines < span ? lines : span;
		if (nlines < 1)
			nlines = 1;
		grid_step = (span + nlines - 1) / nlines;
	} else {
		grid_step = base_stripe_step;
	}

	if (grid_step < 1)
		grid_step = 1;
	return grid_step;
}

static unsigned int
focus_pulse_grid_count(unsigned int span, unsigned int step)
{
	if (!span)
		return 0;
	return (span + step - 1) / step;
}

static void
draw_focus_pulse_for_win(const CompWin *w, long long now)
{
	long long elapsed = now - focus_pulse.start_ms;
	if (elapsed < 0)
		elapsed = 0;
	if (elapsed >= (long long)focus_pulse.duration_ms) {
		if (verbose) {
			fprintf(stderr, "dwmcomp: focus_pulse done seq=%lu win=0x%lx dt=%lldms t=%lld\n",
			        focus_pulse.seq, focus_pulse.win, elapsed, now);
			fflush(stderr);
		}
		focus_pulse.active = 0;
		focus_pulse.pending_start = 0;
		focus_pulse.win = None;
		mark_win_dirty(w, 0);
		return;
	}

	int bw = w->a.border_width;
	int x = w->a.x;
	int y = w->a.y;
	int full_w_i = w->a.width + 2 * bw;
	int full_h_i = w->a.height + 2 * bw;
	if (full_w_i <= 0 || full_h_i <= 0)
		return;
	unsigned int full_w = (unsigned int)full_w_i;
	unsigned int full_h = (unsigned int)full_h_i;

	if (!focus_pulse.enable_fake_opacity) {
		XRenderFillRectangle(dpy, PictOpSrc, back_pic, &focus_pulse.color,
		                     x, y, full_w, full_h);
		return;
	}

	double progress = (double)elapsed / (double)focus_pulse.duration_ms;
	double opacity = focus_pulse.opacity * (1.0 - progress);
	if (opacity <= 0.0)
		return;

	unsigned int grid_step = focus_pulse_resolve_grid_step(
		full_h, focus_pulse.step, focus_pulse.lines);
	unsigned int nrows = focus_pulse_grid_count(full_h, grid_step);
	unsigned int cell_size = (unsigned int)(focus_pulse.line_height * opacity + 0.5);
	if (cell_size < 1)
		cell_size = 1;
	if (cell_size > grid_step)
		cell_size = grid_step;

	int nrects = 0;
	if (focus_pulse.pattern == FOCUS_PULSE_PATTERN_GRID) {
		unsigned int ncols = focus_pulse_grid_count(full_w, grid_step);
		while (nrows && ncols && nrows > MAX_PULSE_RECTS / ncols) {
			grid_step *= 2;
			nrows = focus_pulse_grid_count(full_h, grid_step);
			ncols = focus_pulse_grid_count(full_w, grid_step);
			if (cell_size > grid_step)
				cell_size = grid_step;
		}
		for (unsigned int i = 0; i < nrows; i++) {
			unsigned int ry = i * grid_step;
			unsigned int rem_h = full_h > ry ? full_h - ry : 0;
			unsigned int rh = rem_h < cell_size ? rem_h : cell_size;
			for (unsigned int j = 0; j < ncols; j++) {
				unsigned int rx = j * grid_step;
				unsigned int rem_w = full_w > rx ? full_w - rx : 0;
				unsigned int rw = rem_w < cell_size ? rem_w : cell_size;
				pulse_rects[nrects].x = (short)(x + (int)rx);
				pulse_rects[nrects].y = (short)(y + (int)ry);
				pulse_rects[nrects].width = (unsigned short)rw;
				pulse_rects[nrects].height = (unsigned short)rh;
				nrects++;
			}
		}
	} else {
		while (nrows > MAX_PULSE_RECTS) {
			grid_step *= 2;
			nrows = focus_pulse_grid_count(full_h, grid_step);
			if (cell_size > grid_step)
				cell_size = grid_step;
		}
		for (unsigned int i = 0; i < nrows; i++) {
			unsigned int ry = i * grid_step;
			unsigned int rem_h = full_h > ry ? full_h - ry : 0;
			unsigned int rh = rem_h < cell_size ? rem_h : cell_size;
			pulse_rects[nrects].x = (short)x;
			pulse_rects[nrects].y = (short)(y + (int)ry);
			pulse_rects[nrects].width = (unsigned short)full_w;
			pulse_rects[nrects].height = (unsigned short)rh;
			nrects++;
		}
	}

	if (nrects > 0) {
		XRenderFillRectangles(dpy, PictOpSrc, back_pic, &focus_pulse.color,
		                      pulse_rects, nrects);
	}
}

static int
focus_pulse_timeout_ms(long long now)
{
	if (!focus_pulse.active || focus_pulse.pending_start)
		return -1;

	long long elapsed = now - focus_pulse.start_ms;
	if (elapsed >= (long long)focus_pulse.duration_ms) {
		cancel_focus_pulse("expired");
		return 0;
	}
	if (now >= focus_pulse.next_frame_ms) {
		focus_pulse.next_frame_ms += (long long)focus_pulse.frame_ms;
		if (focus_pulse.next_frame_ms <= now)
			focus_pulse.next_frame_ms = now + (long long)focus_pulse.frame_ms;
		CompWin *pw = find_win(focus_pulse.win);
		if (pw)
			mark_win_dirty(pw, 0);
		else
			mark_full_dirty(0);
		return 0;
	}
	long long rem_frame = focus_pulse.next_frame_ms - now;
	long long rem_end = (focus_pulse.start_ms + (long long)focus_pulse.duration_ms) - now;
	long long rem = rem_frame < rem_end ? rem_frame : rem_end;
	return rem > 0 ? (int)rem : 0;
}

static void
destroy_win(Window id)
{
	CompWin *w = find_win(id);
	if (!w)
		return;
	if (focus_pulse.active && focus_pulse.win == id)
		cancel_focus_pulse("win-destroy");
	maybe_coalesce_on_hide(w, "destroy");
	if (w->mapped && w->a.class != InputOnly && win_on_screen(w))
		mark_win_dirty(w, 1);
	release_win_pixmap(w);
	release_win_damage(w);
	release_win_bounding(w);
	if (w->vis_reg != None) {
		XFixesDestroyRegion(dpy, w->vis_reg);
		w->vis_reg = None;
	}
	unlink_win(w);
	free(w);
}

static void
handle_map(Window id)
{
	CompWin *w = find_win(id);
	if (!w)
		w = add_win(id, 0);
	if (!w)
		return;

	XWindowAttributes wa;
	if (XGetWindowAttributes(dpy, id, &wa))
		w->a = wa;
	w->mapped = 1;
	w->damaged = 0;
	update_win_desktop_type(w);
	release_win_pixmap(w);
	release_win_damage(w);
	release_win_bounding(w);

	if (w->a.class != InputOnly) {
		XRenderPictFormat *fmt = XRenderFindVisualFormat(dpy, w->a.visual);
		w->argb = (fmt && fmt->type == PictTypeDirect && fmt->direct.alphaMask != 0);
		update_win_opaque(w);
		update_win_shaped(w);
		sync_win_damage(w);
		if (w->damage != None) {
			/* Synchronize and discard the initial server-side allocation damage. */
			drain_win_damage(w);
		}
	}

	if (is_normal_onscreen_win(w)) {
		long long now = now_ms();
		w->waiting_paint = 1;
		w->damage_count = 0;
		w->freeze_start_ms = now;
		w->wait_deadline_ms = now + FREEZE_TIMEOUT_MS;
		if (verbose) {
			fprintf(stderr, "dwmcomp: freeze on map win=0x%lx geom=%dx%d+%d+%d argb=%d t=%lld\n",
			        w->id, w->a.width, w->a.height, w->a.x, w->a.y, w->argb, now);
			fflush(stderr);
		}
	}
	if (w->a.class != InputOnly && win_on_screen(w))
		mark_win_dirty(w, 1);
}

static void
handle_unmap(Window id)
{
	CompWin *w = find_win(id);
	if (!w)
		return;
	if (focus_pulse.active && focus_pulse.win == id)
		cancel_focus_pulse("win-unmap");
	maybe_coalesce_on_hide(w, "unmap");
	if (w->mapped && w->a.class != InputOnly && win_on_screen(w))
		mark_win_dirty(w, 1);
	w->mapped = 0;
	w->damaged = 0;
	w->waiting_paint = 0;
	w->wait_deadline_ms = 0;
	release_win_pixmap(w);
	release_win_damage(w);
	release_win_bounding(w);
}

static void
handle_configure(XConfigureEvent *ev)
{
	CompWin *w = find_win(ev->window);
	if (!w)
		return;

	int was_normal_onscreen = is_normal_onscreen_win(w);
	int was_visible = (w->mapped && w->a.class != InputOnly && win_on_screen(w));
	int old_x = w->a.x;
	int old_y = w->a.y;
	int old_bw = w->a.border_width;
	int old_fw = w->a.width + 2 * old_bw;
	int old_fh = w->a.height + 2 * old_bw;
	int old_area = w->a.width * w->a.height;
	int pos_changed = (w->a.x != ev->x || w->a.y != ev->y);
	int size_changed = (w->a.width != ev->width || w->a.height != ev->height ||
	                    w->a.border_width != ev->border_width);

	w->a.x = ev->x;
	w->a.y = ev->y;
	w->a.width = ev->width;
	w->a.height = ev->height;
	w->a.border_width = ev->border_width;
	w->a.override_redirect = ev->override_redirect;

	insert_win_above(w, ev->above);

	if (pos_changed || size_changed)
		release_win_bounding(w);

	sync_win_damage(w);

	int now_visible = (w->mapped && w->a.class != InputOnly && win_on_screen(w));
	if (size_changed) {
		release_win_pixmap(w);
		update_win_opaque(w);
		if (is_normal_onscreen_win(w)) {
			long long now = now_ms();
			int new_area = w->a.width * w->a.height;
			if (new_area < old_area) {
				long long target = now + SHRINK_COALESCE_MS;
				if (target > coalesce_until_ms)
					coalesce_until_ms = target;
			}
			w->waiting_paint = 1;
			w->damage_count = 0;
			w->freeze_start_ms = now;
			w->wait_deadline_ms = now + RESIZE_TIMEOUT_MS;
			drain_win_damage(w);
			if (verbose) {
				fprintf(stderr, "dwmcomp: freeze on resize win=0x%lx geom=%dx%d+%d+%d t=%lld\n",
				        w->id, w->a.width, w->a.height, w->a.x, w->a.y, now);
				fflush(stderr);
			}
		}
	} else if (was_normal_onscreen && !win_on_screen(w)) {
		/* Window moved offscreen (e.g. hidden/tagged away); coalesce if siblings remain. */
		if (count_other_normal_onscreen_wins(w) > 0) {
			long long target = now_ms() + SHRINK_COALESCE_MS;
			if (target > coalesce_until_ms)
				coalesce_until_ms = target;
		}
	}

	if (w->waiting_paint && !win_on_screen(w)) {
		w->waiting_paint = 0;
		w->wait_deadline_ms = 0;
	}
	if (focus_pulse.active && focus_pulse.win == w->id && !win_on_screen(w))
		cancel_focus_pulse("win-offscreen");
	if (was_visible)
		mark_rect_dirty(old_x, old_y, old_fw, old_fh, 1);
	if (now_visible)
		mark_win_dirty(w, 1);
}

static void
handle_damage(XDamageNotifyEvent *ev)
{
	stats.damage_events++;
	CompWin *w = find_win(ev->drawable);
	if (!w)
		return;
	if (!w->mapped || w->a.class == InputOnly || !win_on_screen(w)) {
		stats.offscreen_damage++;
		if (w->damage != None)
			XDamageSubtract(dpy, w->damage, None, None);
		return;
	}

	if (w->waiting_paint) {
		if (w->damage != None)
			XDamageSubtract(dpy, w->damage, None, None);
		long long now = now_ms();
		long long elapsed = now - w->freeze_start_ms;
		w->damage_count++;

		/* Require full-window damage and non-transparent ARGB content before unfreezing. */
		int full_area = (ev->area.width >= w->a.width && ev->area.height >= w->a.height);
		if (!full_area || !win_pixmap_ready(w)) {
			if (verbose) {
				fprintf(stderr, "dwmcomp: wait more win=0x%lx damage#%d area=%dx%d/%dx%d dt=%lldms\n",
				        w->id, w->damage_count, ev->area.width, ev->area.height,
				        w->a.width, w->a.height, elapsed);
				fflush(stderr);
			}
			return;
		}
		if (verbose) {
			fprintf(stderr, "dwmcomp: unfreeze win=0x%lx on damage#%d area=%dx%d+%d+%d dt=%lldms t=%lld\n",
			        w->id, w->damage_count, ev->area.width, ev->area.height,
			        ev->area.x, ev->area.y, elapsed, now);
			fflush(stderr);
		}
		w->waiting_paint = 0;
		w->wait_deadline_ms = 0;
		mark_win_dirty(w, 1);
		return;
	}
	w->damaged = 1;
	dirty = 1;
}

static int
is_frozen(long long now, int *next_timeout_ms)
{
	int frozen = 0;
	int min_rem = -1;

	if (coalesce_until_ms > now) {
		frozen = 1;
		min_rem = (int)(coalesce_until_ms - now);
	} else {
		coalesce_until_ms = 0;
	}

	for (CompWin *w = win_head; w; w = w->next) {
		if (!w->waiting_paint)
			continue;
		if (now >= w->wait_deadline_ms) {
			w->waiting_paint = 0;
			w->wait_deadline_ms = 0;
			if (verbose) {
				fprintf(stderr, "dwmcomp: unfreeze win=0x%lx on timeout t=%lld\n", w->id, now);
				fflush(stderr);
			}
			continue;
		}
		frozen = 1;
		int rem = (int)(w->wait_deadline_ms - now);
		if (min_rem < 0 || rem < min_rem)
			min_rem = rem;
	}

	*next_timeout_ms = min_rem;
	return frozen;
}

static int
win_rects_intersect(const CompWin *a, const CompWin *b)
{
	int abw = a->a.border_width;
	int bbw = b->a.border_width;
	int ax1 = a->a.x;
	int ay1 = a->a.y;
	int ax2 = ax1 + a->a.width + 2 * abw;
	int ay2 = ay1 + a->a.height + 2 * abw;
	int bx1 = b->a.x;
	int by1 = b->a.y;
	int bx2 = bx1 + b->a.width + 2 * bbw;
	int by2 = by1 + b->a.height + 2 * bbw;
	return ax1 < bx2 && bx1 < ax2 && ay1 < by2 && by1 < ay2;
}

static int
win_has_translucent_above(const CompWin *w)
{
	for (CompWin *u = w->next; u; u = u->next) {
		if (!u->mapped || u->a.class == InputOnly || !win_on_screen(u))
			continue;
		if (win_rects_intersect(w, u) && !win_is_opaque(u))
			return 1;
	}
	return 0;
}

static int
try_fast_damage_paint(void)
{
	if (structural_dirty || dirty_full || dirty_reg_nonempty || focus_pulse.active)
		return 0;

	int damaged_count = 0;
	for (CompWin *w = win_head; w; w = w->next) {
		if (!w->damaged)
			continue;
		if (!w->mapped || w->a.class == InputOnly || !win_on_screen(w)) {
			w->damaged = 0;
			if (w->damage != None)
				XDamageSubtract(dpy, w->damage, None, None);
			continue;
		}
		if (!win_is_opaque(w) || w->shaped || w->damage == None)
			return 0;
		if (win_has_translucent_above(w))
			return 0;
		if (!ensure_win_picture(w))
			return 0;
		damaged_count++;
	}

	if (damaged_count == 0) {
		dirty = 0;
		stats.paint_skipped++;
		return 1;
	}

	for (CompWin *w = win_head; w; w = w->next) {
		if (!w->damaged)
			continue;
		XDamageSubtract(dpy, w->damage, None, scratch_reg);
		w->damaged = 0;
		int bw = w->a.border_width;
		XFixesTranslateRegion(dpy, scratch_reg, w->a.x + bw, w->a.y + bw);
		XFixesIntersectRegion(dpy, scratch_reg, scratch_reg, screen_reg);

		/* Clip out any opaque windows stacked above w so only visible pixels blit. */
		for (CompWin *u = w->next; u; u = u->next) {
			if (!u->mapped || u->a.class == InputOnly || !win_on_screen(u))
				continue;
			if (!win_rects_intersect(w, u))
				continue;
			XserverRegion ureg = ensure_win_bounding(u);
			if (ureg != None)
				XFixesSubtractRegion(dpy, scratch_reg, scratch_reg, ureg);
		}

		XFixesSetPictureClipRegion(dpy, overlay_pic, 0, 0, scratch_reg);
		XRenderComposite(dpy, PictOpSrc, w->picture, None, overlay_pic,
		                 0, 0, 0, 0, w->a.x, w->a.y,
		                 w->a.width + 2 * bw, w->a.height + 2 * bw);
		stats.composite_ops++;
	}
	XFixesSetPictureClipRegion(dpy, overlay_pic, 0, 0, None);
	XFlush(dpy);
	dirty = 0;
	stats.paint_actual++;
	stats.paint_fast++;
	return 1;
}

static void
paint_all(void)
{
	stats.paint_calls++;
	if (try_fast_damage_paint())
		return;

	int grabbed = 0;
	if (structural_dirty) {
		/*
		 * Grab the server and sync before structural repaints: if dwm has
		 * already issued a Configure/Map/Unmap on the server that hasn't been
		 * drained from our queue yet, abort this paint and process those
		 * events first (so freeze engages before we render an intermediate frame).
		 */
		XGrabServer(dpy);
		stats.grab_count++;
		XSync(dpy, False);
		if (XPending(dpy)) {
			XUngrabServer(dpy);
			XFlush(dpy);
			stats.grab_aborts++;
			return;
		}
		grabbed = 1;
	}

	long long paint_now = now_ms();
	if (focus_pulse.active && !focus_pulse.pending_start) {
		CompWin *pw = find_win(focus_pulse.win);
		if (!pw || !pw->mapped || pw->a.class == InputOnly || !win_on_screen(pw))
			cancel_focus_pulse("win-unavailable");
		else if (paint_now - focus_pulse.start_ms >= (long long)focus_pulse.duration_ms)
			cancel_focus_pulse("expired");
	}

	for (CompWin *w = win_head; w; w = w->next) {
		if (!w->damaged)
			continue;
		w->damaged = 0;
		if (w->damage == None)
			continue;
		if (dirty_full || !w->mapped || w->a.class == InputOnly || !win_on_screen(w)) {
			XDamageSubtract(dpy, w->damage, None, None);
		} else {
			XDamageSubtract(dpy, w->damage, None, scratch_reg);
			int bw = w->a.border_width;
			XFixesTranslateRegion(dpy, scratch_reg, w->a.x + bw, w->a.y + bw);
			XFixesUnionRegion(dpy, dirty_reg, dirty_reg, scratch_reg);
			dirty_reg_nonempty = 1;
		}
	}

	if (dirty_full) {
		XFixesCopyRegion(dpy, paint_reg, screen_reg);
	} else if (dirty_reg_nonempty) {
		XFixesIntersectRegion(dpy, paint_reg, dirty_reg, screen_reg);
	} else {
		if (grabbed)
			XUngrabServer(dpy);
		dirty = 0;
		structural_dirty = 0;
		stats.paint_skipped++;
		return;
	}

	XFixesSetRegion(dpy, dirty_reg, NULL, 0);
	dirty = 0;
	dirty_full = 0;
	dirty_reg_nonempty = 0;
	structural_dirty = 0;

	int pulse_drawn = 0;
	if (focus_pulse.active && focus_pulse.pending_start) {
		CompWin *pw = find_win(focus_pulse.win);
		if (pw && pw->mapped && pw->a.class != InputOnly && win_on_screen(pw)) {
			focus_pulse.pending_start = 0;
			focus_pulse.start_ms = paint_now;
			focus_pulse.next_frame_ms = paint_now + (long long)focus_pulse.frame_ms;
			if (verbose) {
				fprintf(stderr, "dwmcomp: focus_pulse begin seq=%lu win=0x%lx t=%lld\n",
				        focus_pulse.seq, focus_pulse.win, paint_now);
				fflush(stderr);
			}
		} else {
			focus_pulse.active = 0;
			focus_pulse.pending_start = 0;
			focus_pulse.win = None;
		}
	}

	/* General top-to-bottom occlusion culling: compute exact visible clip per window
	 * and remaining exposed background region in server-side XFixes regions. */
	XFixesCopyRegion(dpy, remain_reg, paint_reg);
	for (CompWin *w = win_tail; w; w = w->prev) {
		w->draw_in_pass = 0;
		if (!w->mapped || w->a.class == InputOnly || !win_on_screen(w))
			continue;
		if (!ensure_win_picture(w))
			continue;
		XserverRegion breg = ensure_win_bounding(w);
		if (w->vis_reg == None)
			w->vis_reg = XFixesCreateRegion(dpy, NULL, 0);
		if (breg != None) {
			XFixesIntersectRegion(dpy, w->vis_reg, remain_reg, breg);
			if (win_is_opaque(w))
				XFixesSubtractRegion(dpy, remain_reg, remain_reg, breg);
		} else {
			XFixesCopyRegion(dpy, w->vis_reg, remain_reg);
		}
		w->draw_in_pass = 1;
	}

	XFixesSetPictureClipRegion(dpy, back_pic, 0, 0, remain_reg);
	if (root_tile != None) {
		XRenderComposite(dpy, PictOpSrc, root_tile, None, back_pic,
		                 0, 0, 0, 0, 0, 0, sw, sh);
	} else {
		XRenderColor bg = { 0x1e00, 0x1e00, 0x1e00, 0xffff };
		XRenderFillRectangle(dpy, PictOpSrc, back_pic, &bg, 0, 0, sw, sh);
	}
	XFixesSetPictureClipRegion(dpy, back_pic, 0, 0, None);

	for (CompWin *w = win_head; w; w = w->next) {
		if (!w->draw_in_pass)
			continue;
		w->draw_in_pass = 0;

		int bw = w->a.border_width;
		int x = w->a.x;
		int y = w->a.y;
		int full_w = w->a.width + 2 * bw;
		int full_h = w->a.height + 2 * bw;

		XFixesSetPictureClipRegion(dpy, back_pic, 0, 0, w->vis_reg);
		int op = win_is_opaque(w) ? PictOpSrc : PictOpOver;
		XRenderComposite(dpy, op, w->picture, None, back_pic,
		                 0, 0, 0, 0, x, y, full_w, full_h);
		stats.composite_ops++;

		if (focus_pulse.active && !focus_pulse.pending_start && w->id == focus_pulse.win) {
			draw_focus_pulse_for_win(w, paint_now);
			pulse_drawn = 1;
		}
		XFixesSetPictureClipRegion(dpy, back_pic, 0, 0, None);
	}

	if (focus_pulse.active && !focus_pulse.pending_start && !pulse_drawn)
		cancel_focus_pulse("not-drawn");

	XFixesSetPictureClipRegion(dpy, overlay_pic, 0, 0, paint_reg);
	XRenderComposite(dpy, PictOpSrc, back_pic, None, overlay_pic,
	                 0, 0, 0, 0, 0, 0, sw, sh);
	XFixesSetPictureClipRegion(dpy, overlay_pic, 0, 0, None);
	stats.composite_ops++;
	stats.paint_actual++;
	stats.paint_general++;

	if (grabbed)
		XUngrabServer(dpy);
	XFlush(dpy);
}

static void
process_event(XEvent *ev)
{
	if (ev->type == damage_event_base + XDamageNotify) {
		handle_damage((XDamageNotifyEvent *)ev);
		return;
	}
	if (ev->type == shape_event_base + ShapeNotify) {
		XShapeEvent *sev = (XShapeEvent *)ev;
		CompWin *w = find_win(sev->window);
		if (w) {
			release_win_bounding(w);
			update_win_shaped(w);
			if (w->mapped && w->a.class != InputOnly && win_on_screen(w))
				mark_win_dirty(w, 1);
		} else {
			mark_full_dirty(1);
		}
		return;
	}

	switch (ev->type) {
	case SelectionClear:
		if (ev->xselectionclear.selection == atom_cm_selection ||
		    ev->xselectionclear.selection == atom_dwmcomp)
			running = 0;
		break;
	case CreateNotify:
		add_win(ev->xcreatewindow.window, 0);
		break;
	case DestroyNotify:
		destroy_win(ev->xdestroywindow.window);
		break;
	case MapNotify:
		handle_map(ev->xmap.window);
		break;
	case UnmapNotify:
		handle_unmap(ev->xunmap.window);
		break;
	case ConfigureNotify:
		handle_configure(&ev->xconfigure);
		break;
	case ReparentNotify:
		if (ev->xreparent.parent == root)
			add_win(ev->xreparent.window, 0);
		else
			destroy_win(ev->xreparent.window);
		break;
	case CirculateNotify:
		if (ev->xcirculate.window != overlay) {
			CompWin *w = find_win(ev->xcirculate.window);
			if (w) {
				if (ev->xcirculate.place == PlaceOnTop) {
					unlink_win(w);
					append_win_top(w);
				} else {
					insert_win_above(w, None);
				}
				if (w->mapped && w->a.class != InputOnly && win_on_screen(w))
					mark_win_dirty(w, 1);
			}
		}
		break;
	case PropertyNotify:
		if (ev->xproperty.window == root) {
			if (ev->xproperty.atom == atom_xrootpmap || ev->xproperty.atom == atom_esetroot) {
				update_root_tile();
				mark_full_dirty(1);
			} else if (ev->xproperty.atom == atom_focus_pulse) {
				if (ev->xproperty.state == PropertyDelete)
					cancel_focus_pulse("property-delete");
				else
					read_focus_pulse();
			}
		} else {
			CompWin *w = find_win(ev->xproperty.window);
			if (w) {
				if (ev->xproperty.atom == atom_wm_opaque_region) {
					int was_opaque = w->opaque_full;
					update_win_opaque(w);
					if (w->opaque_full != was_opaque && w->mapped)
						mark_win_dirty(w, 0);
				} else if (ev->xproperty.atom == atom_wm_window_type) {
					update_win_desktop_type(w);
				}
			}
		}
		break;
	default:
		break;
	}
}

int
main(int argc, char **argv)
{
	for (int i = 1; i < argc; i++) {
		if (strcmp(argv[i], "-v") == 0)
			verbose = 1;
		else if (strcmp(argv[i], "--stats") == 0)
			print_stats_on_exit = 1;
		else if (strcmp(argv[i], "--no-pace") == 0)
			disable_pacing = 1;
	}

	struct sigaction sa;
	memset(&sa, 0, sizeof(sa));
	sa.sa_handler = on_signal;
	sigaction(SIGINT, &sa, NULL);
	sigaction(SIGTERM, &sa, NULL);
	sa.sa_handler = on_usr1;
	sigaction(SIGUSR1, &sa, NULL);

	dpy = XOpenDisplay(NULL);
	if (!dpy) {
		fprintf(stderr, "dwmcomp: failed to open X display\n");
		return 1;
	}
	XSetErrorHandler(xerror_ignore);

	scr = DefaultScreen(dpy);
	root = RootWindow(dpy, scr);
	sw = DisplayWidth(dpy, scr);
	sh = DisplayHeight(dpy, scr);
	root_depth = DefaultDepth(dpy, scr);

	int dummy;
	if (!XCompositeQueryExtension(dpy, &dummy, &dummy) ||
	    !XDamageQueryExtension(dpy, &damage_event_base, &dummy) ||
	    !XFixesQueryExtension(dpy, &dummy, &dummy) ||
	    !XRenderQueryExtension(dpy, &dummy, &dummy) ||
	    !XShapeQueryExtension(dpy, &shape_event_base, &dummy)) {
		fprintf(stderr, "dwmcomp: required X11 extensions missing\n");
		XCloseDisplay(dpy);
		return 1;
	}

	atom_xrootpmap = XInternAtom(dpy, "_XROOTPMAP_ID", False);
	atom_esetroot = XInternAtom(dpy, "ESETROOT_PMAP_ID", False);
	{
		char cm_name[64];
		snprintf(cm_name, sizeof(cm_name), "_DWM_COMP_S%d", scr);
		atom_dwmcomp = XInternAtom(dpy, cm_name, False);
		snprintf(cm_name, sizeof(cm_name), "_NET_WM_CM_S%d", scr);
		atom_cm_selection = XInternAtom(dpy, cm_name, False);
	}
	atom_focus_pulse = XInternAtom(dpy, "_DWM_FOCUS_PULSE", False);
	atom_wm_window_type = XInternAtom(dpy, "_NET_WM_WINDOW_TYPE", False);
	atom_wm_window_type_desktop = XInternAtom(dpy, "_NET_WM_WINDOW_TYPE_DESKTOP", False);
	atom_wm_opaque_region = XInternAtom(dpy, "_NET_WM_OPAQUE_REGION", False);

	root_fmt = XRenderFindVisualFormat(dpy, DefaultVisual(dpy, scr));
	if (!root_fmt) {
		fprintf(stderr, "dwmcomp: failed to find root visual format\n");
		XCloseDisplay(dpy);
		return 1;
	}

	dirty_reg = XFixesCreateRegion(dpy, NULL, 0);
	paint_reg = XFixesCreateRegion(dpy, NULL, 0);
	remain_reg = XFixesCreateRegion(dpy, NULL, 0);
	scratch_reg = XFixesCreateRegion(dpy, NULL, 0);
	{
		XRectangle sr = { 0, 0, (unsigned short)sw, (unsigned short)sh };
		screen_reg = XFixesCreateRegion(dpy, &sr, 1);
	}
	detect_refresh_pacing();

	XGrabServer(dpy);
	if (XGetSelectionOwner(dpy, atom_cm_selection) != None ||
	    XGetSelectionOwner(dpy, atom_dwmcomp) != None) {
		XUngrabServer(dpy);
		fprintf(stderr, "dwmcomp: another compositor is already running\n");
		XCloseDisplay(dpy);
		return 1;
	}
	cm_win = XCreateWindow(dpy, root, -1, -1, 1, 1, 0,
	                       CopyFromParent, InputOnly, CopyFromParent, 0, NULL);
	/* Use a server timestamp for the standard manager selection and announcement. */
	XSelectInput(dpy, cm_win, PropertyChangeMask);
	XChangeProperty(dpy, cm_win, atom_cm_selection, XA_INTEGER, 8,
	                PropModeReplace, NULL, 0);
	XEvent timestamp_event;
	XWindowEvent(dpy, cm_win, PropertyChangeMask, &timestamp_event);
	Time timestamp = timestamp_event.xproperty.time;
	XSetSelectionOwner(dpy, atom_dwmcomp, cm_win, timestamp);
	XSetSelectionOwner(dpy, atom_cm_selection, cm_win, timestamp);
	XCompositeRedirectSubwindows(dpy, root, CompositeRedirectManual);
	overlay = XCompositeGetOverlayWindow(dpy, root);

	XserverRegion empty_reg = XFixesCreateRegion(dpy, NULL, 0);
	XFixesSetWindowShapeRegion(dpy, overlay, ShapeInput, 0, 0, empty_reg);
	XFixesDestroyRegion(dpy, empty_reg);

	XRenderPictureAttributes pa;
	pa.subwindow_mode = IncludeInferiors;
	overlay_pic = XRenderCreatePicture(dpy, overlay, root_fmt, CPSubwindowMode, &pa);

	back_pixmap = XCreatePixmap(dpy, root, sw, sh, root_depth);
	back_pic = XRenderCreatePicture(dpy, back_pixmap, root_fmt, 0, NULL);

	XSelectInput(dpy, root, SubstructureNotifyMask | PropertyChangeMask);
	update_root_tile();

	Window r_ret, p_ret, *children = NULL;
	unsigned int nchildren = 0;
	if (XQueryTree(dpy, root, &r_ret, &p_ret, &children, &nchildren)) {
		for (unsigned int i = 0; i < nchildren; i++)
			add_win(children[i], 1);
		if (children)
			XFree(children);
	}
	XEvent manager_event = {0};
	manager_event.xclient.type = ClientMessage;
	manager_event.xclient.window = root;
	manager_event.xclient.message_type = XInternAtom(dpy, "MANAGER", False);
	manager_event.xclient.format = 32;
	manager_event.xclient.data.l[0] = timestamp;
	manager_event.xclient.data.l[1] = atom_cm_selection;
	manager_event.xclient.data.l[2] = cm_win;
	XSendEvent(dpy, root, False, StructureNotifyMask, &manager_event);
	XUngrabServer(dpy);
	XSync(dpy, False);

	paint_all();
	last_damage_paint_us = now_us();

	int xfd = ConnectionNumber(dpy);
	while (running) {
		if (stats_dump_requested) {
			stats_dump_requested = 0;
			dump_stats();
		}
		while (running && XPending(dpy)) {
			XEvent ev;
			XNextEvent(dpy, &ev);
			process_event(&ev);
		}
		if (!running)
			break;

		int freeze_timeout = -1;
		long long now_cur_us = now_us();
		long long now = now_cur_us / 1000LL;
		int frozen = is_frozen(now, &freeze_timeout);
		int pulse_timeout = -1;
		if (!frozen)
			pulse_timeout = focus_pulse_timeout_ms(now);

		long long pace_timeout_us = -1;
		if (dirty && !frozen) {
			int can_pace = (!structural_dirty && !dirty_full && !dirty_reg_nonempty &&
			                !focus_pulse.active && min_damage_interval_us > 0);
			if (can_pace) {
				long long rem_us = (last_damage_paint_us + min_damage_interval_us) - now_cur_us;
				if (rem_us > 0)
					pace_timeout_us = rem_us;
			}
			if (pace_timeout_us < 0) {
				paint_all();
				last_damage_paint_us = now_us();
				continue;
			}
		}

		long long timeout_us = -1;
		if (freeze_timeout >= 0)
			timeout_us = (long long)freeze_timeout * 1000LL;
		if (pulse_timeout >= 0) {
			long long pus = (long long)pulse_timeout * 1000LL;
			if (timeout_us < 0 || pus < timeout_us)
				timeout_us = pus;
		}
		if (pace_timeout_us >= 0 && (timeout_us < 0 || pace_timeout_us < timeout_us))
			timeout_us = pace_timeout_us;

		fd_set fds;
		FD_ZERO(&fds);
		FD_SET(xfd, &fds);
		struct timeval tv;
		struct timeval *tvp = NULL;
		if (timeout_us >= 0) {
			tv.tv_sec = timeout_us / 1000000LL;
			tv.tv_usec = timeout_us % 1000000LL;
			tvp = &tv;
		}
		int ready = select(xfd + 1, &fds, NULL, NULL, tvp);
		if (ready < 0) {
			if (errno == EINTR) {
				if (stats_dump_requested) {
					stats_dump_requested = 0;
					dump_stats();
				}
				continue;
			}
			break;
		}
	}

	while (win_head)
		destroy_win(win_head->id);
	if (cm_win != None) {
		/* Release our selections without clearing a successor's ownership. */
		XDestroyWindow(dpy, cm_win);
	}
	if (root_tile != None)
		XRenderFreePicture(dpy, root_tile);
	if (back_pic != None)
		XRenderFreePicture(dpy, back_pic);
	if (back_pixmap != None)
		XFreePixmap(dpy, back_pixmap);
	if (overlay_pic != None)
		XRenderFreePicture(dpy, overlay_pic);
	if (dirty_reg != None)
		XFixesDestroyRegion(dpy, dirty_reg);
	if (paint_reg != None)
		XFixesDestroyRegion(dpy, paint_reg);
	if (remain_reg != None)
		XFixesDestroyRegion(dpy, remain_reg);
	if (scratch_reg != None)
		XFixesDestroyRegion(dpy, scratch_reg);
	if (screen_reg != None)
		XFixesDestroyRegion(dpy, screen_reg);
	if (print_stats_on_exit)
		dump_stats();
	XCompositeUnredirectSubwindows(dpy, root, CompositeRedirectManual);
	XCompositeReleaseOverlayWindow(dpy, root);
	XSync(dpy, False);
	XCloseDisplay(dpy);
	return 0;
}
