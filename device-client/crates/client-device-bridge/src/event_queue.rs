use aiagent_device_ipc::{
    BoundedEventBuffer, DeviceStatusSnapshot, EventGapNotification, IpcEvent, IpcEventEnvelope,
};

/// Non-blocking bounded UI event queue tailored for egui frame rendering.
///
/// Coalesces rapid `SnapshotUpdated` frames, caches the latest `DeviceStatusSnapshot`,
/// and tracks `EventGapNotification` resync flags without blocking the UI thread.
#[derive(Debug, Clone)]
pub struct UiEventQueue {
    buffer: BoundedEventBuffer,
    latest_snapshot: Option<DeviceStatusSnapshot>,
    requires_resync: bool,
    last_gap: Option<EventGapNotification>,
}

impl UiEventQueue {
    pub fn new(capacity: usize) -> Self {
        Self {
            buffer: BoundedEventBuffer::new(capacity),
            latest_snapshot: None,
            requires_resync: false,
            last_gap: None,
        }
    }

    /// Sets the authoritative snapshot (e.g., after handshake or explicit `GetSnapshot` resync)
    /// and clears any pending `requires_resync` flag.
    pub fn set_snapshot(&mut self, snapshot: DeviceStatusSnapshot) {
        self.latest_snapshot = Some(snapshot);
        self.requires_resync = false;
    }

    pub fn latest_snapshot(&self) -> Option<&DeviceStatusSnapshot> {
        self.latest_snapshot.as_ref()
    }

    pub fn requires_resync(&self) -> bool {
        self.requires_resync
    }

    pub fn last_gap(&self) -> Option<&EventGapNotification> {
        self.last_gap.as_ref()
    }

    pub fn coalesced_snapshots(&self) -> u64 {
        self.buffer.coalesced_snapshots()
    }

    pub fn queued_len(&self) -> usize {
        self.buffer.len()
    }

    /// Pushes an incoming event envelope into the bounded queue.
    pub fn push_envelope(&mut self, envelope: IpcEventEnvelope) {
        match &envelope.event {
            IpcEvent::SnapshotUpdated(snap) => {
                self.latest_snapshot = Some((**snap).clone());
            }
            IpcEvent::EventGap(gap) => {
                if gap.requires_resync {
                    self.requires_resync = true;
                }
                self.last_gap = Some(gap.clone());
            }
            _ => {}
        }
        self.buffer.push(envelope);
    }

    /// Drains up to `max_batch` events for a single non-blocking egui frame update.
    pub fn drain_for_frame(&mut self, max_batch: usize) -> Vec<IpcEvent> {
        let envelopes = self.buffer.drain(max_batch);
        let mut out = Vec::with_capacity(envelopes.len());
        for env in envelopes {
            if let IpcEvent::EventGap(ref gap) = env.event {
                if gap.requires_resync {
                    self.requires_resync = true;
                }
                self.last_gap = Some(gap.clone());
            }
            out.push(env.event);
        }
        out
    }
}
