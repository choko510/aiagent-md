//! State machine for the Home hover history flyout (UX-01 / V8-T02).
//!
//! Rules from spaces-v8.html:
//! - Hover over Home rail icon opens after 200ms (`HOVER_OPEN_DELAY`).
//! - Leaving Home/flyout closes after ~180ms grace (`LEAVE_GRACE`), unless:
//!   * pointer returned to Home icon or flyout
//!   * search input inside flyout has focus
//!   * flyout was clicked/pinned (`pinned == true`)
//! - Clicking Home icon pins/toggles; Escape or outside click closes immediately.
//! - Overlay never shifts main chat width.

use std::time::{Duration, Instant};

pub const HOVER_OPEN_DELAY: Duration = Duration::from_millis(200);
pub const LEAVE_GRACE: Duration = Duration::from_millis(180);

#[derive(Debug, Clone)]
pub struct HomeFlyoutMachine {
    pub open: bool,
    pub pinned: bool,
    pub home_hovered: bool,
    pub flyout_hovered: bool,
    pub search_focused: bool,
    open_deadline: Option<Instant>,
    close_deadline: Option<Instant>,
}

impl Default for HomeFlyoutMachine {
    fn default() -> Self {
        Self::new()
    }
}

impl HomeFlyoutMachine {
    pub fn new() -> Self {
        Self {
            open: false,
            pinned: false,
            home_hovered: false,
            flyout_hovered: false,
            search_focused: false,
            open_deadline: None,
            close_deadline: None,
        }
    }

    pub fn on_home_hover_enter(&mut self, now: Instant) {
        self.home_hovered = true;
        self.close_deadline = None;
        if !self.open && self.open_deadline.is_none() {
            self.open_deadline = Some(now + HOVER_OPEN_DELAY);
        }
    }

    pub fn on_home_hover_leave(&mut self, now: Instant) {
        self.home_hovered = false;
        self.open_deadline = None;
        self.schedule_close_if_unpinned(now);
    }

    pub fn on_flyout_enter(&mut self) {
        self.flyout_hovered = true;
        self.close_deadline = None;
    }

    pub fn on_flyout_leave(&mut self, now: Instant) {
        self.flyout_hovered = false;
        self.schedule_close_if_unpinned(now);
    }

    pub fn on_search_focus(&mut self, focused: bool, now: Instant) {
        self.search_focused = focused;
        if focused {
            self.close_deadline = None;
        } else {
            self.schedule_close_if_unpinned(now);
        }
    }

    pub fn on_home_click(&mut self) {
        self.open_deadline = None;
        self.close_deadline = None;
        if self.open && self.pinned {
            self.close();
        } else {
            self.open = true;
            self.pinned = true;
        }
    }

    pub fn open_pinned(&mut self) {
        self.open = true;
        self.pinned = true;
        self.open_deadline = None;
        self.close_deadline = None;
    }

    pub fn on_escape(&mut self) -> bool {
        if self.open || self.open_deadline.is_some() {
            self.close();
            true
        } else {
            false
        }
    }

    pub fn on_outside_click(&mut self) {
        if self.open {
            self.close();
        }
    }

    pub fn close(&mut self) {
        self.open = false;
        self.pinned = false;
        self.open_deadline = None;
        self.close_deadline = None;
        self.search_focused = false;
    }

    fn schedule_close_if_unpinned(&mut self, now: Instant) {
        if self.open && !self.pinned && !self.home_hovered && !self.flyout_hovered && !self.search_focused {
            self.close_deadline = Some(now + LEAVE_GRACE);
        }
    }

    /// Advances timers. Returns `Some(next_deadline)` if a future wakeup is needed.
    pub fn tick(&mut self, now: Instant) -> Option<Instant> {
        if let Some(deadline) = self.open_deadline {
            if now >= deadline {
                self.open_deadline = None;
                if self.home_hovered {
                    self.open = true;
                }
            }
        }
        if let Some(deadline) = self.close_deadline {
            if now >= deadline {
                self.close_deadline = None;
                if !self.pinned && !self.home_hovered && !self.flyout_hovered && !self.search_focused {
                    self.open = false;
                }
            }
        }
        match (self.open_deadline, self.close_deadline) {
            (Some(a), Some(b)) => Some(a.min(b)),
            (Some(a), None) => Some(a),
            (None, Some(b)) => Some(b),
            (None, None) => None,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn hover_opens_after_200ms_and_leaves_after_180ms_grace() {
        let t0 = Instant::now();
        let mut m = HomeFlyoutMachine::new();
        m.on_home_hover_enter(t0);
        assert!(!m.open);

        // Before 200ms: still closed
        let next = m.tick(t0 + Duration::from_millis(150));
        assert!(next.is_some());
        assert!(!m.open);

        // At 200ms: opens
        let next = m.tick(t0 + Duration::from_millis(200));
        assert!(next.is_none());
        assert!(m.open);
        assert!(!m.pinned);

        // Leave home icon -> grace period starts (stays open at +100ms)
        let t1 = t0 + Duration::from_millis(220);
        m.on_home_hover_leave(t1);
        m.tick(t1 + Duration::from_millis(100));
        assert!(m.open);

        // Enter flyout before grace expires -> cancels close
        m.on_flyout_enter();
        m.tick(t1 + Duration::from_millis(250));
        assert!(m.open);

        // Leave flyout -> closes after 180ms
        let t2 = t1 + Duration::from_millis(300);
        m.on_flyout_leave(t2);
        m.tick(t2 + Duration::from_millis(179));
        assert!(m.open);
        m.tick(t2 + Duration::from_millis(180));
        assert!(!m.open);
    }

    #[test]
    fn pin_and_escape_and_search_focus() {
        let t0 = Instant::now();
        let mut m = HomeFlyoutMachine::new();
        m.on_home_click();
        assert!(m.open && m.pinned);

        // Hover leave must NOT close pinned flyout
        m.on_flyout_leave(t0);
        m.tick(t0 + Duration::from_secs(1));
        assert!(m.open);

        // Escape closes immediately
        assert!(m.on_escape());
        assert!(!m.open && !m.pinned);

        // Unpinned flyout stays open while search is focused
        m.on_home_hover_enter(t0);
        m.tick(t0 + HOVER_OPEN_DELAY);
        m.on_search_focus(true, t0 + HOVER_OPEN_DELAY);
        m.on_home_hover_leave(t0 + HOVER_OPEN_DELAY);
        m.tick(t0 + Duration::from_secs(2));
        assert!(m.open);
    }
}
