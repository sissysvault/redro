//! macOS-style smooth scrolling for a scroll area.
//!
//! GPUI applies wheel input to a scroll area at once, so a mouse wheel moves a
//! list in whole jumps, and a touchpad stops dead when the fingers lift.
//! `SmoothScroll` takes the area's vertical scroll events in the capture phase
//! (the area never sees them) and moves its `ScrollHandle` itself, one step per
//! frame:
//!
//! - wheel notches glide to their target with an exponential ease-out;
//! - touchpad pixels follow the fingers 1:1, and when the fingers lift the
//!   list keeps the release speed and decelerates, as AppKit does.
//!
//! Put `layer()` as the last child of a `relative()` container that holds the
//! scroll area; its hitbox does not block hover or clicks underneath.

use gpui_kit::*;
use std::cell::RefCell;
use std::collections::VecDeque;
use std::rc::Rc;
use std::time::{Duration, Instant};

/// Time constant of a wheel glide: ~95% of the way after 3 × this.
const GLIDE_TAU: f32 = 0.075;
/// Time constant of momentum decay after the fingers lift.
const MOMENTUM_TAU: f32 = 0.325;
/// A touchpad stream with no events for this long has ended (not every
/// device reports the lift).
const LIFT_GAP: Duration = Duration::from_millis(70);
/// Release speed is measured over this span.
const SPEED_SPAN: Duration = Duration::from_millis(90);
/// Below this speed (px/s) momentum stops.
const MIN_SPEED: f32 = 12.0;
/// Wheel notches scroll this many lines each.
const WHEEL_LINES: f32 = 2.5;

#[derive(PartialEq, Clone, Copy)]
enum Mode {
    Idle,
    Glide,
    Follow,
    Momentum,
}

struct State {
    handle: ScrollHandle,
    mode: Mode,
    target: f32,
    velocity: f32,
    last_input: Instant,
    last_tick: Instant,
    samples: VecDeque<(Instant, f32)>,
}

#[derive(Clone)]
pub struct SmoothScroll(Rc<RefCell<State>>);

impl SmoothScroll {
    pub fn new(handle: ScrollHandle) -> Self {
        let now = Instant::now();
        SmoothScroll(Rc::new(RefCell::new(State {
            handle,
            mode: Mode::Idle,
            target: 0.,
            velocity: 0.,
            last_input: now,
            last_tick: now,
            samples: VecDeque::new(),
        })))
    }

    /// The invisible layer that owns the area's scrolling; see the module docs.
    pub fn layer(&self) -> impl IntoElement {
        let state = self.0.clone();
        canvas(
            |bounds, window, _| window.insert_hitbox(bounds, HitboxBehavior::Normal),
            move |_, hitbox, window, _| {
                let events = state.clone();
                window.on_mouse_event(move |e: &ScrollEvent, phase, window, cx| {
                    if phase != DispatchPhase::Capture || !hitbox.should_handle_scroll(window) {
                        return;
                    }
                    let delta = e.delta.pixel_delta(window.line_height());
                    if delta.y.as_f32() == 0. && e.touch_phase != TouchPhase::Ended {
                        return; // horizontal: not ours
                    }
                    let reduce = cx.reduce_motion();
                    events.borrow_mut().input(e, delta.y.as_f32(), window.line_height().as_f32(), reduce);
                    cx.stop_propagation();
                    window.refresh();
                });
                if state.borrow_mut().step(Instant::now()) {
                    window.request_animation_frame();
                }
            },
        )
        .absolute()
        .top_0()
        .left_0()
        .size_full()
    }
}

impl State {
    fn bounds(&self) -> (f32, f32) {
        (-self.handle.max_offset().y.as_f32().max(0.), 0.)
    }

    fn offset(&self) -> f32 {
        self.handle.offset().y.as_f32()
    }

    fn set(&self, y: f32) {
        let (lo, hi) = self.bounds();
        let x = self.handle.offset().x;
        self.handle.set_offset(point(x, px(y.clamp(lo, hi))));
    }

    fn input(&mut self, e: &ScrollEvent, dy: f32, line: f32, reduce_motion: bool) {
        let now = Instant::now();
        let (lo, hi) = self.bounds();
        if reduce_motion {
            // no glide, no momentum: plain scrolling
            self.set(self.offset() + dy);
            self.mode = Mode::Idle;
            return;
        }
        if e.delta.precise() {
            // touchpad: follow the fingers, remember recent speed
            if self.mode != Mode::Follow {
                self.samples.clear();
            }
            let y = (self.offset() + dy).clamp(lo, hi);
            self.set(y);
            self.target = y;
            self.samples.push_back((now, dy));
            while self.samples.front().map(|(t, _)| now - *t > SPEED_SPAN).unwrap_or(false) {
                self.samples.pop_front();
            }
            self.mode = Mode::Follow;
            if e.touch_phase == TouchPhase::Ended {
                self.release(now);
            }
        } else {
            // wheel notch: glide toward a target that further notches extend
            let step = dy / line * WHEEL_LINES * line;
            let from = if self.mode == Mode::Glide { self.target } else { self.offset() };
            self.target = (from + step).clamp(lo, hi);
            self.mode = Mode::Glide;
            self.velocity = 0.;
        }
        self.last_input = now;
        self.last_tick = now;
    }

    fn release(&mut self, now: Instant) {
        let span = self
            .samples
            .front()
            .map(|(t, _)| (now - *t).as_secs_f32().max(1. / 120.))
            .unwrap_or(1. / 60.);
        let distance: f32 = self.samples.iter().map(|(_, d)| d).sum();
        self.velocity = distance / span;
        self.samples.clear();
        self.mode = if self.velocity.abs() > MIN_SPEED * 4. { Mode::Momentum } else { Mode::Idle };
        self.last_tick = now;
    }

    /// Advance one frame; true while still moving.
    fn step(&mut self, now: Instant) -> bool {
        let dt = (now - self.last_tick).as_secs_f32().min(0.05);
        self.last_tick = now;
        match self.mode {
            Mode::Idle => false,
            Mode::Glide => {
                let y = self.offset();
                let next = y + (self.target - y) * (1. - (-dt / GLIDE_TAU).exp());
                if (self.target - next).abs() < 0.5 {
                    self.set(self.target);
                    self.mode = Mode::Idle;
                    false
                } else {
                    self.set(next);
                    true
                }
            }
            Mode::Follow => {
                if now - self.last_input > LIFT_GAP {
                    // the device did not report the lift: treat the pause as one
                    let last = self.last_input;
                    self.release(last);
                    self.last_tick = now;
                }
                true
            }
            Mode::Momentum => {
                let (lo, hi) = self.bounds();
                let y = self.offset() + self.velocity * dt;
                self.velocity *= (-dt / MOMENTUM_TAU).exp();
                let hit_edge = y <= lo || y >= hi;
                self.set(y);
                if hit_edge || self.velocity.abs() < MIN_SPEED {
                    self.mode = Mode::Idle;
                    self.velocity = 0.;
                    false
                } else {
                    true
                }
            }
        }
    }
}
