//! 窗口规则：按标题 / 类名 / 进程名匹配新出现的窗口，自动落到预设区域。
//!
//! 设计要点：
//! - 优先级 = 规则列表顺序，第一条命中的生效；
//! - 新窗口「首次出现」才触发：主循环维护已处理 XID 集合（见 main.rs），
//!   标题变化、手动拖动、手动应用布局都不会二次触发；
//! - 落位复用 layout::fit_slot + x11.apply_geometry，与九宫格布局同一套
//!   边框补偿 / 尺寸约束逻辑，CSD 窗口也不会跑偏。
//! - Alt+4 走同一套匹配与落位，但忽略「已处理」集合，用于手动复位。

use crate::layout::{self, SizeLimit};
use crate::model::{Rect, RuleField, RuleMode, WindowInfo, WindowRule};
use crate::x11::X11;
use crate::config::Settings;
use anyhow::Result;
use std::collections::{HashMap, HashSet};
use std::time::{Duration, Instant};

/// 预设区域： slug → 百分比矩形 (x, y, width, height)。
/// 面板下拉的选项从这里取，避免 Rust 与 Python 两边各写一份对不上。
pub const PRESETS: &[(&str, &str, (i32, i32, i32, i32))] = &[
    ("whole", "整个屏幕", (0, 0, 100, 100)),
    ("left_half", "左半屏", (0, 0, 50, 100)),
    ("right_half", "右半屏", (50, 0, 50, 100)),
    ("top_half", "上半屏", (0, 0, 100, 50)),
    ("bottom_half", "下半屏", (0, 50, 100, 50)),
    ("left_two_thirds", "左 2/3", (0, 0, 67, 100)),
    ("right_two_thirds", "右 2/3", (33, 0, 67, 100)),
    ("top_left", "左上四分之一", (0, 0, 50, 50)),
    ("top_right", "右上四分之一", (50, 0, 50, 50)),
    ("bottom_left", "左下四分之一", (0, 50, 50, 50)),
    ("bottom_right", "右下四分之一", (50, 50, 50, 50)),
    ("center", "居中半屏", (25, 25, 50, 50)),
];

/// 读取进程名：`/proc/<pid>/comm` 去掉尾部换行；失败返回 None。
/// 调用方在 None 时回退到 class，避免某些程序不写 _NET_WM_PID 就匹配不到。
pub fn process_name(pid: i32) -> Option<String> {
    if pid <= 0 {
        return None;
    }
    let raw = std::fs::read_to_string(format!("/proc/{}/comm", pid)).ok()?;
    let name = raw.trim();
    if name.is_empty() { None } else { Some(name.to_string()) }
}

/// 取规则指定字段的实际值。Process 字段读不到时回退 class。
pub fn field_value(rule: &WindowRule, win: &WindowInfo) -> String {
    match rule.field {
        RuleField::Title => win.title.clone(),
        RuleField::Class => win.class.clone(),
        RuleField::Process => process_name(win.pid).unwrap_or_else(|| win.class.clone()),
    }
}

/// 单条规则是否匹配窗口。空 pattern 永不匹配（避免误伤所有窗口）。
pub fn matches_rule(rule: &WindowRule, win: &WindowInfo) -> bool {
    if !rule.enabled || rule.pattern.trim().is_empty() {
        return false;
    }
    let value = field_value(rule, win);
    if value.is_empty() {
        return false;
    }
    let needle = rule.pattern.trim();
    match rule.mode {
        RuleMode::Fuzzy => value.to_lowercase().contains(&needle.to_lowercase()),
        RuleMode::Exact => value.to_lowercase() == needle.to_lowercase(),
    }
}

/// 按优先级（列表顺序）取第一条匹配规则。
pub fn first_match<'a>(rules: &'a [WindowRule], win: &WindowInfo) -> Option<&'a WindowRule> {
    rules.iter().find(|r| matches_rule(r, win))
}

/// 把预设或自定义区域解析成工作区 `area` 内的绝对像素矩形。
/// 未知预设名回退整屏；自定义百分比夹到 0-100。
pub fn region_rect(rule: &WindowRule, area: Rect) -> Rect {
    let pct = if rule.preset == "custom" {
        let c = &rule.custom;
        (
            c.x.clamp(0, 100),
            c.y.clamp(0, 100),
            c.width.clamp(1, 100),
            c.height.clamp(1, 100),
        )
    } else {
        PRESETS
            .iter()
            .find(|(slug, _, _)| *slug == rule.preset)
            .map(|(_, _, p)| *p)
            .unwrap_or((0, 0, 100, 100))
    };
    let x = area.x + area.width * pct.0 / 100;
    let y = area.y + area.height * pct.1 / 100;
    let w = (area.width * pct.2 / 100).max(1);
    let h = (area.height * pct.3 / 100).max(1);
    // 尾部对齐到工作区右/下边界，避免 67%+33% 取整后留下一条 1px 缝。
    let w = if pct.0 + pct.2 >= 100 { (area.x + area.width - x).max(1) } else { w };
    let h = if pct.1 + pct.3 >= 100 { (area.y + area.height - y).max(1) } else { h };
    Rect::new(x, y, w, h)
}

/// 按规则把窗口落到指定区域。只改目标窗口，其它窗口保持原位。
///
/// 与 Alt+3 居中浮动的差别仅在于目标矩形来自规则；边框补偿、尺寸约束、
/// 回读纠正全部复用同一套逻辑，保证 CSD 窗口（浏览器/VSCode）不跑偏。
pub fn apply_rule(x: &X11, win: &WindowInfo, rule: &WindowRule, settings: &Settings) -> Result<()> {
    let areas = x.workareas()?;
    if areas.is_empty() {
        return Ok(());
    }
    let area = areas.get(win.area_index(&areas)).copied().unwrap_or(areas[0]);
    let slot = region_rect(rule, area);

    // 实时重读：窗口可能刚出现、状态在变，用旧快照补偿会偏。
    let live = x.window_by_id(&win.id).unwrap_or_else(|_| win.clone());
    let limit = SizeLimit::new(
        x.min_size_of(&live.id).unwrap_or((0, 0)),
        x.max_size_of(&live.id),
    );
    let frame = if settings.frame_compensation { live.frame } else { Default::default() };
    let goal = layout::fit_slot(slot, limit, frame);
    x.apply_geometry(&live, goal, settings)?;

    // 回读纠正：与 layout::apply_in_area 一致，等 WM 处理完再拉回目标。
    std::thread::sleep(std::time::Duration::from_millis(120));
    if let Ok(fresh) = x.window_by_id(&win.id) {
        let _ = x.correct_geometry(&fresh, goal, settings);
    }
    Ok(())
}

/// 判断窗口是否应跳过自动规则：仅全屏。
///
/// 最小化 / 最大化都不再跳过：
/// - 最小化：deepin 下很多程序（文件管理器、豆包）「先 map 成 hidden、再恢复」，
///   旧逻辑在 300ms 判定点看到 hidden 就丢弃，XID 进 seen 后再也不触发，正是
///   「规则保存了但重开窗口没反应」的根因。hidden 窗口照常落位几何，不改可见态。
/// - 最大化：程序常以最大化启动，规则本就是要把窗口摆到指定区域，
///   apply_geometry 自带清最大化逻辑，跳过它等于规则对这类程序失效。
pub fn should_skip(win: &WindowInfo) -> bool {
    win.fullscreen
}

/// 从窗口列表里挑出新出现的 XID（不在 seen 中），并按规则处理。
/// 返回新加入 seen 的窗口数量。延迟稳定由主循环负责（先记 XID，300ms 后再匹配）。
pub fn collect_new_ids(windows: &[WindowInfo], seen: &mut HashSet<String>) -> Vec<String> {
    let mut fresh = Vec::new();
    for w in windows {
        if seen.insert(w.id.clone()) {
            fresh.push(w.id.clone());
        }
    }
    fresh
}

/// XID 被 WM 复用：类名或 PID 变了就说明是新进程/新窗口。
/// 清掉 seen/hidden 标记，下一次 collect_new_ids 会把它当新窗口重新触发。
pub fn detect_reused(
    windows: &[WindowInfo],
    seen: &mut HashSet<String>,
    hidden: &mut HashMap<String, bool>,
    sigs: &mut HashMap<String, (String, i32)>,
) -> Vec<String> {
    let mut reused = Vec::new();
    for w in windows {
        let sig = (w.class.clone(), w.pid);
        if let Some(prev) = sigs.get(&w.id) {
            if prev != &sig {
                seen.remove(&w.id);
                hidden.remove(&w.id);
                reused.push(w.id.clone());
            }
        }
        sigs.insert(w.id.clone(), sig);
    }
    reused
}

/// 连续消失超过 ttl 的 XID 从 seen/hidden 中清除。
/// 用户关掉程序再打开时，哪怕 WM 分了同一个 XID，也会按新窗口重新匹配；
/// 短暂读取失败（1~2 个 tick）不会误清，避免已摆好的窗口被反复重排。
pub fn prune_vanished(
    seen: &mut HashSet<String>,
    hidden: &mut HashMap<String, bool>,
    sigs: &mut HashMap<String, (String, i32)>,
    missing: &mut HashMap<String, Instant>,
    current: &HashSet<String>,
    now: Instant,
    ttl: Duration,
) -> Vec<String> {
    let mut expired = Vec::new();
    for id in seen.iter() {
        if !current.contains(id) {
            let since = missing.entry(id.clone()).or_insert(now);
            if now.duration_since(*since) >= ttl {
                expired.push(id.clone());
            }
        }
    }
    for id in current {
        missing.remove(id);
    }
    for id in &expired {
        seen.remove(id);
        hidden.remove(id);
        sigs.remove(id);
        missing.remove(id);
    }
    expired
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::model::{FrameExtents, RuleField, RuleMode};

    fn win(title: &str, class: &str, pid: i32) -> WindowInfo {
        WindowInfo {
            id: "0x1".into(),
            desktop: 0,
            pid,
            rect: Rect::new(0, 0, 100, 100),
            class: class.into(),
            title: title.into(),
            frame: FrameExtents::default(),
            gtk_frame: FrameExtents::default(),
            maximized_vert: false,
            maximized_horz: false,
            fullscreen: false,
            hidden: false,
        }
    }

    fn rule(field: RuleField, mode: RuleMode, pattern: &str) -> WindowRule {
        WindowRule {
            enabled: true,
            name: "test".into(),
            field,
            mode,
            pattern: pattern.into(),
            ..Default::default()
        }
    }

    #[test]
    fn fuzzy_title_case_insensitive() {
        let w = win("Visual Studio Code - main.rs", "code", 123);
        assert!(matches_rule(&rule(RuleField::Title, RuleMode::Fuzzy, "vs code"), &win("VS Code", "code", 0)));
        assert!(matches_rule(&rule(RuleField::Title, RuleMode::Fuzzy, "main.RS"), &w));
        assert!(!matches_rule(&rule(RuleField::Title, RuleMode::Fuzzy, "chrome"), &w));
    }

    #[test]
    fn exact_class_and_disabled_rule() {
        let w = win("随便什么标题", "google-chrome", 0);
        assert!(matches_rule(&rule(RuleField::Class, RuleMode::Exact, "GOOGLE-CHROME"), &w));
        assert!(!matches_rule(&rule(RuleField::Class, RuleMode::Exact, "chrome"), &w));
        let mut r = rule(RuleField::Class, RuleMode::Fuzzy, "chrome");
        r.enabled = false;
        assert!(!matches_rule(&r, &w));
    }

    #[test]
    fn empty_pattern_never_matches() {
        let w = win("标题", "class", 0);
        assert!(!matches_rule(&rule(RuleField::Title, RuleMode::Fuzzy, ""), &w));
        assert!(!matches_rule(&rule(RuleField::Title, RuleMode::Fuzzy, "   "), &w));
    }

    #[test]
    fn first_match_respects_priority() {
        let w = win("Chrome 浏览器", "google-chrome", 0);
        let rules = vec![
            rule(RuleField::Title, RuleMode::Fuzzy, "chrome"),
            rule(RuleField::Class, RuleMode::Exact, "google-chrome"),
        ];
        let hit = first_match(&rules, &w).unwrap();
        assert_eq!(hit.field, RuleField::Title);
    }

    #[test]
    fn preset_and_custom_regions() {
        let area = Rect::new(0, 0, 1920, 1080);
        let mut r = rule(RuleField::Title, RuleMode::Fuzzy, "x");
        assert_eq!(region_rect(&r, area), Rect::new(960, 540, 960, 540));
        r.preset = "left_two_thirds".into();
        assert_eq!(region_rect(&r, area), Rect::new(0, 0, 1286, 1080));
        r.preset = "custom".into();
        r.custom = Rect::new(10, 20, 30, 40);
        assert_eq!(region_rect(&r, area), Rect::new(192, 216, 576, 432));
    }

    #[test]
    fn preset_tail_alignment() {
        let area = Rect::new(0, 0, 1920, 1080);
        let mut r = rule(RuleField::Title, RuleMode::Fuzzy, "x");
        r.preset = "right_half".into();
        let got = region_rect(&r, area);
        assert_eq!(got.x + got.width, 1920);
    }

    #[test]
    fn should_skip_only_fullscreen() {
        let mut w = win("t", "c", 0);
        assert!(!should_skip(&w));
        w.maximized_vert = true;
        assert!(!should_skip(&w));
        w.maximized_vert = false;
        w.hidden = true;
        assert!(!should_skip(&w));
        w.fullscreen = true;
        assert!(should_skip(&w));
    }

    #[test]
    fn collect_new_ids_deduplicates() {
        let mut a = win("a", "a", 0);
        a.id = "0x1".into();
        let mut b = win("b", "b", 0);
        b.id = "0x2".into();
        let ws = vec![a, b];
        let mut seen = HashSet::new();
        assert_eq!(collect_new_ids(&ws, &mut seen).len(), 2);
        assert_eq!(collect_new_ids(&ws, &mut seen).len(), 0);
    }

    #[test]
    fn reused_xid_is_treated_as_new_window() {
        let mut seen = HashSet::new();
        let mut hidden = HashMap::new();
        let mut sigs = HashMap::new();
        let old = win("Edge", "microsoft-edge", 100);
        seen.insert(old.id.clone());
        hidden.insert(old.id.clone(), false);
        sigs.insert(old.id.clone(), ("microsoft-edge".into(), 100));

        // 同一 XID 换了个 PID：WM 把 XID 复用给了新开的窗口。
        let fresh = win("Edge 新窗口", "microsoft-edge", 200);
        let reused = detect_reused(&[fresh.clone()], &mut seen, &mut hidden, &mut sigs);
        assert_eq!(reused, vec!["0x1".to_string()]);
        assert!(!seen.contains("0x1"));
        assert!(!hidden.contains_key("0x1"));
        assert_eq!(collect_new_ids(&[fresh], &mut seen), vec!["0x1".to_string()]);
    }

    #[test]
    fn vanished_window_is_retriggered_after_ttl() {
        let mut seen = HashSet::new();
        let mut hidden = HashMap::new();
        let mut sigs = HashMap::new();
        let mut missing = HashMap::new();
        let w = win("Edge", "microsoft-edge", 100);
        seen.insert(w.id.clone());
        hidden.insert(w.id.clone(), false);
        sigs.insert(w.id.clone(), (w.class.clone(), w.pid));

        let now = Instant::now();
        let current = HashSet::new(); // 窗口已关闭
        let ttl = Duration::from_millis(1500);
        assert!(prune_vanished(&mut seen, &mut hidden, &mut sigs,
                               &mut missing, &current, now, ttl).is_empty());
        assert!(seen.contains("0x1")); // 1 次轮询的读取抖动不该误清

        let later = now + Duration::from_millis(1600);
        let expired = prune_vanished(&mut seen, &mut hidden, &mut sigs,
                                     &mut missing, &current, later, ttl);
        assert_eq!(expired, vec!["0x1".to_string()]);
        assert!(!seen.contains("0x1"));
        assert!(!hidden.contains_key("0x1"));

        // 关闭后重开：同一 XID 再次出现，按新窗口触发。
        let reopened = win("Edge", "microsoft-edge", 100);
        assert_eq!(collect_new_ids(&[reopened], &mut seen), vec!["0x1".to_string()]);
    }
}
