//! Design tokens extracted directly from approved UX baseline `spaces-v8.html`.

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Rgba {
    pub r: u8,
    pub g: u8,
    pub b: u8,
    pub a: u8,
}

impl Rgba {
    pub const fn rgb(r: u8, g: u8, b: u8) -> Self {
        Self { r, g, b, a: 255 }
    }

    pub const fn rgba(r: u8, g: u8, b: u8, a: u8) -> Self {
        Self { r, g, b, a }
    }
}

#[derive(Debug, Clone, Copy)]
pub struct ThemeTokens {
    pub is_light: bool,
    pub rail: Rgba,
    pub bg: Rgba,
    pub side: Rgba,
    pub raised: Rgba,
    pub hover: Rgba,
    pub selected: Rgba,
    pub line: Rgba,
    pub fg: Rgba,
    pub muted: Rgba,
    pub accent: Rgba,
    pub solid: Rgba,
    pub green: Rgba,
    pub travel_bg: Rgba,
    pub travel_fg: Rgba,
    pub travel_active: Rgba,
    pub notif_bg: Rgba,
    pub notif_fg: Rgba,
    pub wait: Rgba,
    pub done: Rgba,
    pub danger: Rgba,
    pub avatar_user: Rgba,
    pub avatar_ai: Rgba,
    pub profile_bg: Rgba,
    pub code_bg: Rgba,
}

pub const DARK_TOKENS: ThemeTokens = ThemeTokens {
    is_light: false,
    rail: Rgba::rgb(0x17, 0x18, 0x1c),
    bg: Rgba::rgb(0x25, 0x26, 0x2c),
    side: Rgba::rgb(0x20, 0x21, 0x26),
    raised: Rgba::rgb(0x2d, 0x2e, 0x36),
    hover: Rgba::rgba(0xff, 0xff, 0xff, 0x08),
    selected: Rgba::rgb(0x38, 0x39, 0x41),
    line: Rgba::rgba(0xff, 0xff, 0xff, 0x0d),
    fg: Rgba::rgb(0xe7, 0xe7, 0xeb),
    muted: Rgba::rgb(0x9b, 0x9d, 0xa8),
    accent: Rgba::rgb(0xaa, 0xa8, 0xfa),
    solid: Rgba::rgb(0x77, 0x73, 0xce),
    green: Rgba::rgb(0x80, 0xc9, 0xab),
    travel_bg: Rgba::rgb(0x25, 0x4b, 0x46),
    travel_fg: Rgba::rgb(0xa2, 0xe3, 0xce),
    travel_active: Rgba::rgb(0x37, 0x7e, 0x70),
    notif_bg: Rgba::rgb(0xda, 0x91, 0x65),
    notif_fg: Rgba::rgb(0x16, 0x17, 0x19),
    wait: Rgba::rgb(0xe1, 0xab, 0x69),
    done: Rgba::rgb(0x82, 0xa7, 0xda),
    danger: Rgba::rgb(0xef, 0x99, 0x99),
    avatar_user: Rgba::rgb(0x96, 0x7e, 0x6c),
    avatar_ai: Rgba::rgb(0x65, 0x63, 0x9f),
    profile_bg: Rgba::rgb(0xa8, 0x8b, 0x79),
    code_bg: Rgba::rgb(0x1b, 0x1c, 0x22),
};

pub const LIGHT_TOKENS: ThemeTokens = ThemeTokens {
    is_light: true,
    rail: Rgba::rgb(0xe7, 0xe7, 0xed),
    bg: Rgba::rgb(0xfa, 0xfa, 0xfa),
    side: Rgba::rgb(0xf0, 0xf0, 0xf4),
    raised: Rgba::rgb(0xff, 0xff, 0xff),
    hover: Rgba::rgba(0x00, 0x00, 0x00, 0x06),
    selected: Rgba::rgb(0xe1, 0xe1, 0xeb),
    line: Rgba::rgba(0x00, 0x00, 0x00, 0x10),
    fg: Rgba::rgb(0x29, 0x29, 0x32),
    muted: Rgba::rgb(0x76, 0x76, 0x81),
    accent: Rgba::rgb(0x68, 0x60, 0xbb),
    solid: Rgba::rgb(0x77, 0x73, 0xce),
    green: Rgba::rgb(0x32, 0x87, 0x68),
    travel_bg: Rgba::rgb(0xd4, 0xee, 0xe5),
    travel_fg: Rgba::rgb(0x1d, 0x5c, 0x4c),
    travel_active: Rgba::rgb(0x37, 0x7e, 0x70),
    notif_bg: Rgba::rgb(0xda, 0x91, 0x65),
    notif_fg: Rgba::rgb(0x16, 0x17, 0x19),
    wait: Rgba::rgb(0xc7, 0x7d, 0x28),
    done: Rgba::rgb(0x4b, 0x75, 0xb8),
    danger: Rgba::rgb(0xc8, 0x4b, 0x4b),
    avatar_user: Rgba::rgb(0x96, 0x7e, 0x6c),
    avatar_ai: Rgba::rgb(0x65, 0x63, 0x9f),
    profile_bg: Rgba::rgb(0xa8, 0x8b, 0x79),
    code_bg: Rgba::rgb(0xec, 0xed, 0xf2),
};

pub const RAIL_WIDTH: f32 = 76.0;
pub const CHANNEL_LIST_WIDTH: f32 = 228.0;
pub const RIGHT_PANEL_WIDTH: f32 = 310.0;
pub const FLYOUT_WIDTH: f32 = 282.0;
pub const HEADER_HEIGHT: f32 = 66.0;
pub const PERSONAL_FEED_MAX_WIDTH: f32 = 800.0;
pub const SPACE_FEED_MAX_WIDTH: f32 = 1000.0;
