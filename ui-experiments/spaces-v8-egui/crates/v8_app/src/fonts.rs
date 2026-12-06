use eframe::egui::{self, FontData, FontDefinitions, FontFamily};
use std::path::Path;

#[derive(Debug, Clone)]
pub struct LoadedFontInfo {
    pub proportional_jp: Option<String>,
    pub monospace_font: Option<String>,
}

/// Loads Windows Japanese fonts (NotoSansJP / Yu Gothic / Meiryo / BIZ UDGothic)
/// so CJK characters never render tofu, plus Consolas for monospace code blocks.
pub fn install_system_fonts(ctx: &egui::Context) -> LoadedFontInfo {
    let mut fonts = FontDefinitions::default();
    let mut info = LoadedFontInfo {
        proportional_jp: None,
        monospace_font: None,
    };

    let jp_candidates = [
        r"C:\Windows\Fonts\NotoSansJP-VF.ttf",
        r"C:\Windows\Fonts\YuGothM.ttc",
        r"C:\Windows\Fonts\YuGothR.ttc",
        r"C:\Windows\Fonts\meiryo.ttc",
        r"C:\Windows\Fonts\BIZ-UDGothicR.ttc",
        r"C:\Windows\Fonts\msgothic.ttc",
    ];

    for path in jp_candidates {
        if Path::new(path).exists() {
            if let Ok(bytes) = std::fs::read(path) {
                let name = "jp-primary".to_owned();
                fonts
                    .font_data
                    .insert(name.clone(), FontData::from_owned(bytes).into());
                fonts
                    .families
                    .entry(FontFamily::Proportional)
                    .or_default()
                    .insert(0, name.clone());
                // Also append as fallback in Monospace so Japanese inside code blocks renders cleanly.
                fonts
                    .families
                    .entry(FontFamily::Monospace)
                    .or_default()
                    .push(name);
                info.proportional_jp = Some(path.to_string());
                break;
            }
        }
    }

    let mono_candidates = [
        r"C:\Windows\Fonts\consola.ttf",
        r"C:\Windows\Fonts\BIZ-UDGothicR.ttc",
    ];
    for path in mono_candidates {
        if Path::new(path).exists() {
            if let Ok(bytes) = std::fs::read(path) {
                let name = "mono-primary".to_owned();
                fonts
                    .font_data
                    .insert(name.clone(), FontData::from_owned(bytes).into());
                fonts
                    .families
                    .entry(FontFamily::Monospace)
                    .or_default()
                    .insert(0, name);
                info.monospace_font = Some(path.to_string());
                break;
            }
        }
    }

    ctx.set_fonts(fonts);
    info
}
