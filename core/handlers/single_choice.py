"""单选题 handler.

兼容多种 U校园页面:
- React build 的 .questions--questionDefault-XXX(原项目用)
- 通用结构:含 input[type=radio][value=A/B/...]
"""
from __future__ import annotations

from typing import List

from playwright.sync_api import ElementHandle, Page

from .. import logger
from ..unipus.api_client import ParsedAnswer
from .base import QuestionHandler


_SELECTORS = [
    # 旧版本 minified 选择器(原项目)
    ".questions--questionDefault-2XLzl.undefined",
    # 通用兜底:含 radio 输入的题目容器
    "div.question:has(input[type=radio])",
    "[class*=questionDefault]",
]


def _normalize_choice(raw: str) -> str:
    """把答案标准化为 'A' / 'B' / ... 单字符."""
    if not raw:
        return ""
    s = raw.strip().upper()
    # 服务器有时返回 "A. xxx" 或 "正确答案:A",抓首个字母
    for ch in s:
        if "A" <= ch <= "G":
            return ch
    return s


class SingleChoiceHandler(QuestionHandler):
    name = "single-choice"

    def detect(self, page: Page) -> List[ElementHandle]:
        seen: list[ElementHandle] = []
        seen_ids: set[str] = set()
        for sel in _SELECTORS:
            try:
                for el in page.query_selector_all(sel):
                    # 关键:**必须真的含有 radio 输入**,不然不算单选题
                    # 否则像 [class*=questionDefault] 这种宽 selector
                    # 会把所有题目容器(包括简答 textarea / 填空)抢走
                    try:
                        if not el.query_selector("input[type=radio]"):
                            continue
                    except Exception:
                        continue
                    # 去重:用 outerHTML 长度+前 80 字 hash 简单识别
                    key = (el.evaluate("e => e.getBoundingClientRect().top + ',' + e.tagName") or "")
                    if key in seen_ids:
                        continue
                    seen_ids.add(key)
                    seen.append(el)
            except Exception:
                continue
        # 过滤不可见
        visible = [el for el in seen if _safe_is_visible(el)]
        if visible:
            return visible

        # 新版 U校园兜底: 按 input[type=radio] 的 name 分组, 找每组的最小公共祖先容器
        try:
            groups_handle = page.evaluate_handle(
                """
                () => {
                    const radios = Array.from(document.querySelectorAll('input[type=radio]'));
                    const byName = new Map();
                    for (const r of radios) {
                        const key = r.name || ('__anon_' + radios.indexOf(r));
                        if (!byName.has(key)) byName.set(key, []);
                        byName.get(key).push(r);
                    }
                    const lca = (els) => {
                        if (els.length === 1) return els[0].parentElement || els[0];
                        let cur = els[0].parentElement;
                        while (cur) {
                            if (els.every(e => cur.contains(e))) return cur;
                            cur = cur.parentElement;
                        }
                        return els[0].parentElement || els[0];
                    };
                    return Array.from(byName.values()).map(lca);
                }
                """
            )
            props = groups_handle.get_properties()
            fallback = [h.as_element() for h in props.values() if h.as_element() is not None]
            visible_fb = [el for el in fallback if _safe_is_visible(el)]
            if visible_fb:
                return visible_fb
        except Exception:
            pass

        # 新版 U校园 AI (ucontent.unipus.cn) 兜底:
        # 选择题用自定义圆形 div/span 显示 A/B/C/D，不含原生 <input type=radio>
        try:
            custom_handle = page.evaluate_handle(
                """
                () => {
                    const isVis = (el) => {
                        const r = el.getBoundingClientRect();
                        return r.width > 8 && r.width <= 64 && r.height > 8 && r.height <= 64;
                    };
                    const leafLetter = (el) => {
                        if (el.children.length > 0) return '';
                        const t = (el.textContent || '').trim();
                        return /^[A-G]$/.test(t) ? t : '';
                    };
                    const allBadges = [];
                    for (const el of document.querySelectorAll('div, span, li, button, label, p')) {
                        const ch = leafLetter(el);
                        if (ch && isVis(el)) allBadges.push({ el, ch });
                    }
                    const aBadges = allBadges.filter(b => b.ch === 'A');
                    const containers = [];
                    const seen = new Set();
                    for (const ab of aBadges) {
                        let cur = ab.el.parentElement;
                        let best = null;
                        for (let depth = 0; depth < 8 && cur && cur !== document.body; depth++) {
                            const inside = allBadges.filter(b => cur.contains(b.el));
                            const aCount = inside.filter(b => b.ch === 'A').length;
                            if (aCount > 1) break;
                            const letters = new Set(inside.map(b => b.ch));
                            if (letters.has('A') && letters.has('B') && (letters.has('C') || inside.length >= 2)) {
                                best = cur;
                                break;
                            }
                            cur = cur.parentElement;
                        }
                        if (best && !seen.has(best)) {
                            seen.add(best);
                            containers.push(best);
                        }
                    }
                    return containers;
                }
                """
            )
            props = custom_handle.get_properties()
            custom_els = [h.as_element() for h in props.values() if h.as_element() is not None]
            return [el for el in custom_els if _safe_is_visible(el)]
        except Exception:
            return []

    def fill(self, page: Page, element: ElementHandle, answer: ParsedAnswer) -> bool:
        if not answer.answers:
            return False
        choice = _normalize_choice(str(answer.answers[0]))
        if not choice:
            logger.warn(f"[{self.name}] 答案无法解析: {answer.answers!r}")
            return False
        try:
            # 1) 优先原生 input[type=radio]
            radios = element.query_selector_all("input[type=radio]")
            if radios:
                radio = element.query_selector(f'input[type=radio][value="{choice}"]')
                if radio is None:
                    idx = ord(choice) - ord("A")
                    if 0 <= idx < len(radios):
                        radio = radios[idx]
                    else:
                        return False
                try:
                    radio.click(timeout=1500)
                except Exception:
                    label = radio.evaluate_handle("e => e.closest('label') || e.parentElement").as_element()
                    if label is not None:
                        label.click(timeout=1500, force=True)
                    else:
                        radio.click(timeout=1500, force=True)
                return True

            # 2) 新版 U校园 AI 自定义 A/B/C/D 圆形选项按钮(同时兼容单选与多选如 "A; B; D" / "ABC")
            raw_str = str(answer.answers[0]).strip().upper()
            letters = []
            for ch in raw_str:
                if "A" <= ch <= "G" and ch not in letters:
                    letters.append(ch)
            targets = letters if letters else [choice]
            clicked_any = False
            for tgt in targets:
                badge_handle = element.evaluate_handle(
                    """
                    (root, target) => {
                        for (const el of root.querySelectorAll('div, span, li, button, label, p')) {
                            if (el.children.length > 0) continue;
                            const t = (el.textContent || '').trim().toUpperCase();
                            if (t !== target) continue;
                            const r = el.getBoundingClientRect();
                            if (r.width > 8 && r.width <= 64 && r.height > 8 && r.height <= 64) {
                                return el;
                            }
                        }
                        return null;
                    }
                    """,
                    tgt,
                )
                badge = badge_handle.as_element()
                if badge is None:
                    continue
                badge.scroll_into_view_if_needed(timeout=2000)
                badge.click(timeout=1500)
                clicked_any = True
            return clicked_any
        except Exception as e:
            logger.warn(f"[{self.name}] 点击 {choice} 失败: {e}")
            return False


def _safe_is_visible(el: ElementHandle) -> bool:
    try:
        return el.is_visible()
    except Exception:
        return False
