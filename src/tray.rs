//! SNI（Status Notifier Item）托盘图标实现。

use crate::menu;
use anyhow::Result;
use std::sync::{Arc, Mutex};
use tokio::sync::mpsc::UnboundedSender;
use zbus::{interface, zvariant::ObjectPath, Connection};

pub struct StatusNotifierItem {
    title: String,
    icon_name: String,
    dark: bool,
    /// 左键激活通道：单击/双击都投递「窗口排列」。
    click_tx: Arc<Mutex<Option<UnboundedSender<i32>>>>,
}

/// 精确像素的图标数据（QImage::Format_ARGB32，little-endian 内存序 B,G,R,A）。
/// 直接给托盘，图案与启动器一致：蓝底白色四宫格；各尺寸按 SVG 几何独立重绘，
/// 不缩放位图，保证小尺寸下边缘清晰。
macro_rules! argb {
    ($name:literal, $size:literal) => {
        ($size, include_bytes!(concat!("../assets/argb/status-", $name, "-", $size, ".argb")).as_slice())
    };
}
// 14/16/22/24/32/48/64 各档都由启动器 SVG 几何独立重绘并高倍抗锯齿；
// 白色实心四宫格在小尺寸下仍完整可辨，主题名也统一为 lithezones。
static LIGHT_ICONS: &[(i32, &[u8])] = &[
    argb!("light", 14), argb!("light", 16), argb!("light", 22), argb!("light", 24),
    argb!("light", 32), argb!("light", 48), argb!("light", 64),
    argb!("light", 96), argb!("light", 128),
];
static DARK_ICONS: &[(i32, &[u8])] = &[
    argb!("dark", 14), argb!("dark", 16), argb!("dark", 22), argb!("dark", 24),
    argb!("dark", 32), argb!("dark", 48), argb!("dark", 64),
    argb!("dark", 96), argb!("dark", 128),
];

#[interface(name = "org.kde.StatusNotifierItem")]
impl StatusNotifierItem {
    #[zbus(property)]
    fn id(&self) -> String {
        "lithezones".to_string()
    }

    #[zbus(property)]
    fn category(&self) -> String {
        "ApplicationStatus".to_string()
    }

    #[zbus(property)]
    fn title(&self) -> String {
        self.title.clone()
    }

    #[zbus(property)]
    fn status(&self) -> String {
        "Active".to_string()
    }

    #[zbus(property)]
    fn icon_name(&self) -> String {
        self.icon_name.clone()
    }

    /// 直接提供各尺寸位图，托盘无需按主题名缩放 PNG（缩放会让 2px 描边变成灰边）。
    #[zbus(property)]
    fn icon_pixmap(&self) -> Vec<(i32, i32, Vec<u8>)> {
        let src = if self.dark { DARK_ICONS } else { LIGHT_ICONS };
        src.iter()
            .map(|(size, data)| (*size, *size, data.to_vec()))
            .collect()
    }

    /// 额外图标搜索路径。带上它 QIcon::fromTheme 才能找到我们安装的
    /// scalable SVG，作为 IconPixmap 之外的兜底。
    #[zbus(property)]
    fn icon_theme_path(&self) -> Vec<String> {
        let mut paths = Vec::new();
        if let Ok(home) = std::env::var("HOME") {
            paths.push(format!("{}/.local/share/icons", home));
        }
        paths.push("/usr/share/icons".to_string());
        paths
    }

    #[zbus(property)]
    fn menu(&self) -> ObjectPath<'static> {
        ObjectPath::from_static_str("/Menu").unwrap()
    }

    #[zbus(property)]
    fn item_is_menu(&self) -> bool {
        false
    }

    /// 左键单击/双击都直接打开窗口排列。
    /// 之前的"第一次点击等 320ms、没等到第二次就返回错误让托盘弹菜单"方案，
    /// 在真实 DDE 托盘里表现为单击不弹窗；用户要的是单击就进窗口排列。
    /// 双击会来两次 Activate，handle_menu_click 里已有"面板已开则切标签并置前"
    /// 的去重逻辑，不会开出第二个窗口。
    async fn activate(&self, _x: i32, _y: i32) -> zbus::fdo::Result<()> {
        if let Some(tx) = self.click_tx.lock().unwrap().as_ref() {
            let _ = tx.send(menu::ids::WINDOW_MANAGER);
        }
        Ok(())
    }

    fn secondary_activate(&self, _x: i32, _y: i32) {}

    fn context_menu(&self, _x: i32, _y: i32) {}

    fn scroll(&self, _delta: i32, _orientation: &str) {}
}

/// 发布 SNI 对象并注册到 Watcher。
pub async fn publish(
    conn: &Connection,
    path: &str,
    bus_name: &str,
    dark: bool,
    click_tx: Arc<Mutex<Option<UnboundedSender<i32>>>>,
) -> Result<()> {
    // IconPixmap 已提供与启动器同款的蓝白四宫格位图；主题名也统一为 lithezones，
    // 即使托盘回退到 QIcon::fromTheme 也不会再变回旧黑色线框图标。
    let icon_name = "lithezones".to_string();
    let item = StatusNotifierItem {
        title: "轻格分窗".to_string(),
        icon_name,
        dark,
        click_tx,
    };
    conn.object_server().at(path, item).await?;

    conn.call_method(
        Some("org.kde.StatusNotifierWatcher"),
        "/StatusNotifierWatcher",
        Some("org.kde.StatusNotifierWatcher"),
        "RegisterStatusNotifierItem",
        &(bus_name,),
    )
    .await?;
    Ok(())
}
