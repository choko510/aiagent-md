use client_transport::routes::ROUTE_MODELS;
use client_transport::{
    ActivityResponseDto, ChannelDto, MessageDto, MessagePageInfoDto, MessagePageQuery,
    PersonalChatDto, ProductClient, SpaceDto, StudioStateDto, TransportError,
};
use serde::{Deserialize, Serialize};
use std::fmt;

/// Full initial/reconciliation snapshot fetched from the Product API.
#[derive(Debug, Clone)]
pub struct LiveSyncPayload {
    pub auth_label: String,
    pub user_id: String,
    pub tenant_id: Option<String>,
    pub auth_mode: String,
    pub workspace_id: String,
    pub chats: Vec<PersonalChatDto>,
    pub spaces: Vec<SpaceDto>,
    pub channels: Vec<ChannelDto>,
    pub messages: Vec<MessageDto>,
    pub page_info: MessagePageInfoDto,
    pub activity: ActivityResponseDto,
    pub studio: StudioStateDto,
}

#[derive(Debug)]
pub enum SyncFailure {
    Unauthenticated(String),
    Transport(TransportError),
}

impl fmt::Display for SyncFailure {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Unauthenticated(reason) => write!(f, "unauthenticated: {reason}"),
            Self::Transport(err) => write!(f, "{err}"),
        }
    }
}

impl std::error::Error for SyncFailure {}

impl From<TransportError> for SyncFailure {
    fn from(value: TransportError) -> Self {
        match value {
            TransportError::HttpStatus {
                status: 401 | 403,
                message,
                ..
            } => Self::Unauthenticated(message),
            other => Self::Transport(other),
        }
    }
}

/// Fetches the authenticated session plus initial chats, spaces, channels,
/// messages, activity, and studio state.
pub fn perform_full_sync(client: &ProductClient) -> Result<LiveSyncPayload, SyncFailure> {
    let sess = client.get_auth_session()?;
    if !sess.authenticated {
        return Err(SyncFailure::Unauthenticated(
            "Session is not authenticated (authenticated=false)".to_string(),
        ));
    }
    let user_id = sess.user_id.unwrap_or_else(|| "user".to_string());
    let tenant_id = sess.tenant_id;
    let auth_mode = sess.auth_mode.unwrap_or_else(|| "session".to_string());
    let workspace_id = sess
        .workspace_id
        .unwrap_or_else(|| "default-workspace".to_string());
    let auth_label = format!("{user_id} ({auth_mode})");

    let chats = client.list_chats()?;
    let spaces = client.list_spaces()?;
    let channels = if let Some(sp) = spaces.first() {
        client.list_space_channels(&sp.id)?
    } else {
        Vec::new()
    };
    let (messages, page_info) = if let Some(ch) = channels.first() {
        let page = client.list_channel_messages_page(
            &ch.id,
            &MessagePageQuery {
                before: None,
                after: None,
                limit: Some(100),
            },
        )?;
        (page.items, page.page_info)
    } else {
        (Vec::new(), MessagePageInfoDto::default())
    };
    let activity = client.get_activity(Some("all"), Some(50))?;
    let studio = client.get_studio_state()?;

    Ok(LiveSyncPayload {
        auth_label,
        user_id,
        tenant_id,
        auth_mode,
        workspace_id,
        chats,
        spaces,
        channels,
        messages,
        page_info,
        activity,
        studio,
    })
}

/// Entry in `GET /v1/models`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ModelCatalogEntryDto {
    pub model: String,
    #[serde(default)]
    pub enabled: bool,
    #[serde(default)]
    pub status: Option<String>,
    #[serde(default)]
    pub reason: Option<String>,
    #[serde(default)]
    pub selectable: bool,
    #[serde(default)]
    pub external_recipient: bool,
}

/// Response payload from `GET /v1/models`.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ModelCatalogDto {
    #[serde(default)]
    pub schema_version: Option<String>,
    #[serde(default)]
    pub gateway_connected: bool,
    #[serde(default)]
    pub catalog_revision: Option<String>,
    #[serde(default)]
    pub reason: Option<String>,
    #[serde(default)]
    pub models: Vec<ModelCatalogEntryDto>,
}

impl ModelCatalogDto {
    /// Returns only server-authorized, enabled, selectable model identifiers.
    /// Fail-closed: when `gateway_connected` is `false`, returns an empty list.
    #[must_use]
    pub fn selectable_models(&self) -> Vec<String> {
        if !self.gateway_connected {
            return Vec::new();
        }
        self.models
            .iter()
            .filter(|m| m.enabled && m.selectable && !m.model.trim().is_empty())
            .map(|m| m.model.clone())
            .collect()
    }
}

/// Fetches the model catalog from `GET /v1/models` via canonical [`ROUTE_MODELS`].
///
/// Fail-closed: transport, auth, or parse errors are returned as `Err` rather
/// than fabricating fallback model lists.
pub fn fetch_model_catalog(client: &ProductClient) -> Result<ModelCatalogDto, TransportError> {
    client.get_json::<ModelCatalogDto>(ROUTE_MODELS)
}
