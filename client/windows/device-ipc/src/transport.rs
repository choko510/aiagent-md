use std::collections::VecDeque;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::time::Duration;

use crate::error::IpcError;
use crate::protocol::{
    decode_frame, encode_frame, CommandRequest, CommandResponse, DeviceStatusSnapshot,
    EventGapNotification, HandshakeHello, IpcCommand, IpcEvent, IpcEventEnvelope, IpcWireMessage,
    LeaseSummary, IPC_PROTOCOL_VERSION,
};
use crate::security::SecretNonce;
use crate::session::verify_handshake_ack;

/// Cooperative cancellation token shared with blocking IPC operations.
#[derive(Debug, Clone, Default)]
pub struct CancelToken {
    cancelled: Arc<AtomicBool>,
}

impl CancelToken {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn cancel(&self) {
        self.cancelled.store(true, Ordering::SeqCst);
    }

    pub fn is_cancelled(&self) -> bool {
        self.cancelled.load(Ordering::SeqCst)
    }
}

/// Abstract IPC frame transport implemented by both the Windows Named Pipe transport
/// and the cross-platform bounded in-memory duplex transport for deterministic testing.
pub trait IpcTransport {
    /// Sends a complete length-prefixed wire frame.
    fn send_raw_frame(&mut self, frame: &[u8]) -> Result<(), IpcError>;

    /// Receives a complete length-prefixed wire frame, blocking until one arrives or cancelled/closed.
    fn recv_raw_frame(&mut self) -> Result<Vec<u8>, IpcError>;

    /// Attempts to receive a complete length-prefixed wire frame without blocking.
    fn try_recv_raw_frame(&mut self) -> Result<Option<Vec<u8>>, IpcError>;

    /// Returns the OS-verified process ID of the connected peer.
    fn peer_pid(&self) -> Result<u32, IpcError>;

    /// Closes this transport endpoint.
    fn close(&mut self) -> Result<(), IpcError>;

    /// Encodes and sends a typed `IpcWireMessage` with frame bounds enforcement.
    fn send_message(&mut self, msg: &IpcWireMessage) -> Result<(), IpcError> {
        let frame = encode_frame(msg)?;
        self.send_raw_frame(&frame)
    }

    /// Receives and decodes a typed `IpcWireMessage` with frame bounds, UTF-8, and JSON validation.
    fn recv_message(&mut self) -> Result<IpcWireMessage, IpcError> {
        let frame = self.recv_raw_frame()?;
        let (msg, consumed) = decode_frame::<IpcWireMessage>(&frame)?;
        if consumed != frame.len() {
            return Err(IpcError::MalformedJson(format!(
                "trailing bytes after frame: consumed {consumed}, total {}",
                frame.len()
            )));
        }
        Ok(msg)
    }

    /// Non-blocking variant of `recv_message`.
    fn try_recv_message(&mut self) -> Result<Option<IpcWireMessage>, IpcError> {
        match self.try_recv_raw_frame()? {
            Some(frame) => {
                let (msg, consumed) = decode_frame::<IpcWireMessage>(&frame)?;
                if consumed != frame.len() {
                    return Err(IpcError::MalformedJson(format!(
                        "trailing bytes after frame: consumed {consumed}, total {}",
                        frame.len()
                    )));
                }
                Ok(Some(msg))
            }
            None => Ok(None),
        }
    }
}

#[derive(Debug)]
struct ChannelQueue {
    frames: VecDeque<Vec<u8>>,
    capacity: usize,
    closed: bool,
}

#[derive(Debug)]
struct SharedQueue {
    state: Mutex<ChannelQueue>,
    cv: Condvar,
}

impl SharedQueue {
    fn new(capacity: usize) -> Self {
        Self {
            state: Mutex::new(ChannelQueue {
                frames: VecDeque::with_capacity(capacity),
                capacity: capacity.max(1),
                closed: false,
            }),
            cv: Condvar::new(),
        }
    }

    fn push(&self, frame: Vec<u8>, cancel: &CancelToken) -> Result<(), IpcError> {
        if cancel.is_cancelled() {
            return Err(IpcError::Cancelled);
        }
        let mut guard = self.state.lock().map_err(|_| IpcError::Closed)?;
        if guard.closed {
            return Err(IpcError::Closed);
        }
        if guard.frames.len() >= guard.capacity {
            return Err(IpcError::BackpressureExceeded {
                capacity: guard.capacity,
            });
        }
        guard.frames.push_back(frame);
        self.cv.notify_all();
        Ok(())
    }

    fn pop_blocking(
        &self,
        cancel: &CancelToken,
        timeout: Option<Duration>,
    ) -> Result<Vec<u8>, IpcError> {
        let mut guard = self.state.lock().map_err(|_| IpcError::Closed)?;
        loop {
            if cancel.is_cancelled() {
                return Err(IpcError::Cancelled);
            }
            if let Some(frame) = guard.frames.pop_front() {
                return Ok(frame);
            }
            if guard.closed {
                return Err(IpcError::Closed);
            }
            match timeout {
                Some(dur) => {
                    let (new_guard, wait_res) = self
                        .cv
                        .wait_timeout(guard, dur)
                        .map_err(|_| IpcError::Closed)?;
                    guard = new_guard;
                    if wait_res.timed_out() && guard.frames.is_empty() && !guard.closed {
                        if cancel.is_cancelled() {
                            return Err(IpcError::Cancelled);
                        }
                        return Err(IpcError::Timeout);
                    }
                }
                None => {
                    // Poll with short interval so CancelToken cancellation wakes cleanly even
                    // if cancel() was called externally without notifying the condvar.
                    let (new_guard, _) = self
                        .cv
                        .wait_timeout(guard, Duration::from_millis(5))
                        .map_err(|_| IpcError::Closed)?;
                    guard = new_guard;
                }
            }
        }
    }

    fn try_pop(&self, cancel: &CancelToken) -> Result<Option<Vec<u8>>, IpcError> {
        if cancel.is_cancelled() {
            return Err(IpcError::Cancelled);
        }
        let mut guard = self.state.lock().map_err(|_| IpcError::Closed)?;
        if let Some(frame) = guard.frames.pop_front() {
            return Ok(Some(frame));
        }
        if guard.closed {
            return Err(IpcError::Closed);
        }
        Ok(None)
    }

    fn close(&self) {
        if let Ok(mut guard) = self.state.lock() {
            guard.closed = true;
            self.cv.notify_all();
        }
    }

    fn notify_all(&self) {
        self.cv.notify_all();
    }
}

/// Bounded in-memory duplex transport endpoint for deterministic cross-platform testing.
#[derive(Debug, Clone)]
pub struct InMemoryEndpoint {
    tx: Arc<SharedQueue>,
    rx: Arc<SharedQueue>,
    peer_pid: u32,
    cancel: CancelToken,
    read_timeout: Option<Duration>,
}

impl InMemoryEndpoint {
    /// Creates a connected pair of bounded in-memory endpoints `(client_end, server_end)`.
    pub fn pair(capacity: usize, client_pid: u32, server_pid: u32) -> (Self, Self) {
        let c2s = Arc::new(SharedQueue::new(capacity));
        let s2c = Arc::new(SharedQueue::new(capacity));
        let client = Self {
            tx: Arc::clone(&c2s),
            rx: Arc::clone(&s2c),
            peer_pid: server_pid,
            cancel: CancelToken::new(),
            read_timeout: None,
        };
        let server = Self {
            tx: s2c,
            rx: c2s,
            peer_pid: client_pid,
            cancel: CancelToken::new(),
            read_timeout: None,
        };
        (client, server)
    }

    /// Attaches a cooperative `CancelToken` to this endpoint.
    pub fn with_cancel_token(mut self, token: CancelToken) -> Self {
        self.cancel = token;
        self
    }

    /// Configures a read timeout on blocking `recv_raw_frame` calls.
    pub fn with_read_timeout(mut self, timeout: Duration) -> Self {
        self.read_timeout = Some(timeout);
        self
    }

    /// Returns a clone of this endpoint's cancellation token.
    pub fn cancel_token(&self) -> CancelToken {
        self.cancel.clone()
    }

    /// Wakes any blocked receiver (e.g., after cancelling the token).
    pub fn wake(&self) {
        self.rx.notify_all();
        self.tx.notify_all();
    }
}

impl IpcTransport for InMemoryEndpoint {
    fn send_raw_frame(&mut self, frame: &[u8]) -> Result<(), IpcError> {
        self.tx.push(frame.to_vec(), &self.cancel)
    }

    fn recv_raw_frame(&mut self) -> Result<Vec<u8>, IpcError> {
        self.rx.pop_blocking(&self.cancel, self.read_timeout)
    }

    fn try_recv_raw_frame(&mut self) -> Result<Option<Vec<u8>>, IpcError> {
        self.rx.try_pop(&self.cancel)
    }

    fn peer_pid(&self) -> Result<u32, IpcError> {
        Ok(self.peer_pid)
    }

    fn close(&mut self) -> Result<(), IpcError> {
        self.tx.close();
        self.rx.close();
        Ok(())
    }
}

/// Bounded event queue with `SnapshotUpdated` coalescing and `EventGapNotification` synthesis.
#[derive(Debug, Clone)]
pub struct BoundedEventBuffer {
    capacity: usize,
    queue: VecDeque<IpcEventEnvelope>,
    last_enqueued_seq: u64,
    last_delivered_seq: u64,
    dropped_count: u64,
    coalesced_snapshots: u64,
}

impl BoundedEventBuffer {
    pub fn new(capacity: usize) -> Self {
        Self {
            capacity: capacity.max(1),
            queue: VecDeque::with_capacity(capacity.max(1)),
            last_enqueued_seq: 0,
            last_delivered_seq: 0,
            dropped_count: 0,
            coalesced_snapshots: 0,
        }
    }

    pub fn len(&self) -> usize {
        self.queue.len()
    }

    pub fn is_empty(&self) -> bool {
        self.queue.is_empty()
    }

    pub fn capacity(&self) -> usize {
        self.capacity
    }

    pub fn dropped_count(&self) -> u64 {
        self.dropped_count
    }

    pub fn coalesced_snapshots(&self) -> u64 {
        self.coalesced_snapshots
    }

    /// Pushes an incoming `IpcEventEnvelope` into the bounded buffer.
    ///
    /// - If the event is `SnapshotUpdated` and an older `SnapshotUpdated` is already queued,
    ///   the older snapshot is coalesced (replaced) without causing an event gap.
    /// - If sequence numbers jump (`envelope.seq > last_enqueued_seq + 1`), an `EventGap` is
    ///   recorded.
    /// - If the buffer is full for non-coalescable events, the oldest queued event is evicted
    ///   and `dropped_count` is incremented so the consumer receives an `EventGapNotification`.
    pub fn push(&mut self, envelope: IpcEventEnvelope) {
        if self.last_enqueued_seq > 0 && envelope.seq > self.last_enqueued_seq + 1 {
            self.dropped_count += envelope.seq - (self.last_enqueued_seq + 1);
        }
        self.last_enqueued_seq = self.last_enqueued_seq.max(envelope.seq);

        if matches!(envelope.event, IpcEvent::SnapshotUpdated(_)) {
            if let Some(pos) = self
                .queue
                .iter()
                .position(|e| matches!(e.event, IpcEvent::SnapshotUpdated(_)))
            {
                self.queue.remove(pos);
                self.coalesced_snapshots += 1;
                self.queue.push_back(envelope);
                return;
            }
        }

        if self.queue.len() >= self.capacity && self.queue.pop_front().is_some() {
            self.dropped_count += 1;
        }
        self.queue.push_back(envelope);
    }

    /// Drains up to `max_events` from the queue, prepending a synthesized `EventGapNotification`
    /// whenever events were dropped due to backpressure or sequence discontinuity.
    pub fn drain(&mut self, max_events: usize) -> Vec<IpcEventEnvelope> {
        let mut out = Vec::new();
        if max_events == 0 {
            return out;
        }
        if self.dropped_count > 0 {
            let next_available_seq = self
                .queue
                .front()
                .map(|e| e.seq)
                .unwrap_or(self.last_enqueued_seq);
            let session_id = self
                .queue
                .front()
                .map(|e| e.session_id.clone())
                .unwrap_or_default();
            let gap = EventGapNotification {
                dropped_count: self.dropped_count,
                last_delivered_seq: self.last_delivered_seq,
                next_available_seq,
                requires_resync: true,
            };
            self.dropped_count = 0;
            out.push(IpcEventEnvelope {
                session_id,
                seq: next_available_seq,
                event: IpcEvent::EventGap(gap),
            });
            if out.len() >= max_events {
                return out;
            }
        }
        while out.len() < max_events {
            match self.queue.pop_front() {
                Some(env) => {
                    self.last_delivered_seq = self.last_delivered_seq.max(env.seq);
                    out.push(env);
                }
                None => break,
            }
        }
        out
    }
}

/// Client-side IPC session managing handshake, monotonic generation counter, lease ID,
/// and interleaved event buffering over any `IpcTransport`.
pub struct IpcClientSession<T: IpcTransport> {
    transport: T,
    session_id: String,
    client_pid: u32,
    server_pid: u32,
    next_generation: u64,
    lease: Option<LeaseSummary>,
    latest_snapshot: DeviceStatusSnapshot,
    event_buffer: BoundedEventBuffer,
}

impl<T: IpcTransport> IpcClientSession<T> {
    /// Performs the versioned CSPRNG handshake over `transport` and restores the initial snapshot.
    pub fn connect(
        mut transport: T,
        client_pid: u32,
        request_controller_lease: bool,
        account_scope: impl Into<String>,
        event_buffer_capacity: usize,
    ) -> Result<Self, IpcError> {
        let server_pid = transport.peer_pid()?;
        let client_nonce = SecretNonce::generate()?;
        let hello = HandshakeHello {
            protocol_version: IPC_PROTOCOL_VERSION,
            client_pid,
            client_nonce,
            request_controller_lease,
            account_scope: account_scope.into(),
        };
        transport.send_message(&IpcWireMessage::HandshakeHello(hello.clone()))?;
        let reply = transport.recv_message()?;
        let ack = match reply {
            IpcWireMessage::HandshakeAck(ack) => *ack,
            other => {
                return Err(IpcError::HandshakeFailed(format!(
                    "expected HandshakeAck, received {:?}",
                    std::mem::discriminant(&other)
                )));
            }
        };
        verify_handshake_ack(&hello, &ack, server_pid)?;

        Ok(Self {
            transport,
            session_id: ack.session_id,
            client_pid,
            server_pid,
            next_generation: ack.initial_generation.saturating_add(1),
            lease: ack.lease,
            latest_snapshot: ack.snapshot,
            event_buffer: BoundedEventBuffer::new(event_buffer_capacity),
        })
    }

    pub fn session_id(&self) -> &str {
        &self.session_id
    }

    pub fn server_pid(&self) -> u32 {
        self.server_pid
    }

    pub fn lease(&self) -> Option<&LeaseSummary> {
        self.lease.as_ref()
    }

    pub fn latest_snapshot(&self) -> &DeviceStatusSnapshot {
        &self.latest_snapshot
    }

    pub fn next_generation(&self) -> u64 {
        self.next_generation
    }

    /// Sends a generation-fenced command request and waits for the matching `CommandResponse`.
    /// Any interleaved `EventPush` frames are stored in the bounded event buffer.
    pub fn send_command(
        &mut self,
        request_id: impl Into<String>,
        command: IpcCommand,
    ) -> Result<CommandResponse, IpcError> {
        let req_id = request_id.into();
        let generation = self.next_generation;
        self.next_generation = self.next_generation.saturating_add(1);

        let req = CommandRequest {
            protocol_version: IPC_PROTOCOL_VERSION,
            session_id: self.session_id.clone(),
            generation,
            lease_id: self.lease.as_ref().map(|l| l.lease_id.clone()),
            client_pid: self.client_pid,
            request_id: req_id.clone(),
            command,
        };
        self.transport
            .send_message(&IpcWireMessage::CommandRequest(req))?;

        loop {
            match self.transport.recv_message()? {
                IpcWireMessage::CommandResponse(resp) => {
                    if resp.protocol_version != IPC_PROTOCOL_VERSION {
                        return Err(IpcError::VersionMismatch {
                            client: IPC_PROTOCOL_VERSION,
                            server: resp.protocol_version,
                        });
                    }
                    if resp.session_id != self.session_id {
                        return Err(IpcError::SessionMismatch {
                            expected: self.session_id.clone(),
                            actual: resp.session_id,
                        });
                    }
                    if resp.request_id != req_id {
                        return Err(IpcError::HandshakeFailed(format!(
                            "mismatched response request_id: expected {req_id}, got {}",
                            resp.request_id
                        )));
                    }
                    if let crate::protocol::CommandResult::Ok(
                        crate::protocol::CommandAck::Snapshot(ref snap),
                    ) = resp.result
                    {
                        self.latest_snapshot = (**snap).clone();
                    }
                    return Ok(resp);
                }
                IpcWireMessage::EventPush(env) => {
                    if env.session_id == self.session_id {
                        if let IpcEvent::SnapshotUpdated(ref snap) = env.event {
                            self.latest_snapshot = (**snap).clone();
                        }
                        self.event_buffer.push(env);
                    }
                }
                other => {
                    return Err(IpcError::HandshakeFailed(format!(
                        "unexpected wire message while awaiting CommandResponse: {:?}",
                        std::mem::discriminant(&other)
                    )));
                }
            }
        }
    }

    /// Non-blocking poll that reads any available pushed events from the transport
    /// and drains up to `max_events` from the bounded event buffer.
    pub fn poll_events(&mut self, max_events: usize) -> Result<Vec<IpcEventEnvelope>, IpcError> {
        while let Some(msg) = self.transport.try_recv_message()? {
            if let IpcWireMessage::EventPush(env) = msg {
                if env.session_id == self.session_id {
                    if let IpcEvent::SnapshotUpdated(ref snap) = env.event {
                        self.latest_snapshot = (**snap).clone();
                    }
                    self.event_buffer.push(env);
                }
            }
        }
        Ok(self.event_buffer.drain(max_events))
    }

    /// Closes the underlying transport.
    pub fn close(&mut self) -> Result<(), IpcError> {
        self.transport.close()
    }
}

#[cfg(target_os = "windows")]
pub use crate::windows_pipe::{
    WindowsPipeClient as NamedPipeClient, WindowsPipeServer as NamedPipeServer, WindowsPipeStream,
};

/// Production Named Pipe server entrypoint on non-Windows platforms.
/// Always fails closed with `IpcError::UnsupportedPlatform("Windows-only Named Pipe IPC")`.
#[cfg(not(target_os = "windows"))]
#[derive(Debug)]
pub struct NamedPipeServer;

#[cfg(not(target_os = "windows"))]
impl NamedPipeServer {
    pub fn bind_current_user() -> Result<Self, IpcError> {
        Err(IpcError::UnsupportedPlatform("Windows-only Named Pipe IPC"))
    }
}

/// Production Named Pipe client entrypoint on non-Windows platforms.
/// Always fails closed with `IpcError::UnsupportedPlatform("Windows-only Named Pipe IPC")`.
#[cfg(not(target_os = "windows"))]
#[derive(Debug)]
pub struct NamedPipeClient;

#[cfg(not(target_os = "windows"))]
impl NamedPipeClient {
    pub fn connect_current_user() -> Result<Self, IpcError> {
        Err(IpcError::UnsupportedPlatform("Windows-only Named Pipe IPC"))
    }
}
