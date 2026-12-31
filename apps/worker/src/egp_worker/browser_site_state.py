"""Shared browser state helpers for e-GP site-level UI errors and stage readiness."""

from __future__ import annotations

import re
import time

_SITE_ERROR_TOAST_JS = r"""() => {
    const compact = (value) => (value || '').replace(/\s+/g, '');
    const isVisible = (el) => {
        if (!el) return false;
        const style = window.getComputedStyle(el);
        return style.display !== 'none'
            && style.visibility !== 'hidden'
            && style.opacity !== '0'
            && (el.offsetParent !== null || style.position === 'fixed');
    };
    const matchesToast = (el) => {
        const text = compact(el.textContent || '');
        return text.includes('ระบบเกิดข้อผิดพลาด')
            && text.includes('กรุณาตรวจสอบ');
    };
    return Array.from(
        document.querySelectorAll(
            '[role="alert"], .toast, .alert, .toast-error, .swal2-popup'
        )
    ).some((el) => isVisible(el) && matchesToast(el));
}"""

_BLANK_SPA_SHELL_JS = r"""() => {
    if (!document || !document.body) return true;
    const isVisible = (el) => {
        if (!el) return false;
        const style = window.getComputedStyle(el);
        if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') {
            return false;
        }
        const rect = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
        return Boolean(
            el.offsetParent !== null
            || style.position === 'fixed'
            || (rect && rect.width > 0 && rect.height > 0)
        );
    };
    const rawText = String(document.body.innerText || '').trim();
    const compact = rawText.replace(/\s+/g, ' ').trim().toLowerCase();
    const loadingOnly = (
        !compact
        || /^(?:loading(?:\.{0,3})?|please wait(?:\.{0,3})?|กำลังโหลด(?:\.{0,3})?|กำลังประมวลผล(?:\.{0,3})?|กรุณารอสักครู่(?:\.{0,3})?)$/.test(compact)
    );
    const hasVisibleControl = Array.from(
        document.querySelectorAll('button, input:not([type="hidden"]), select, table, a[href]')
    ).some(isVisible);
    if (loadingOnly && !hasVisibleControl) {
        return true;
    }
    const visibleSpinner = Array.from(
        document.querySelectorAll(
            '[aria-busy="true"], .loading-overlay, .ngx-spinner-overlay, .spinner-border'
        )
    ).some(isVisible);
    if (visibleSpinner) {
        return true;
    }
    return false;
}"""

_LANDING_PAGE_READY_JS = r"""() => {
    if (!document || !document.body) return false;
    const isVisible = (el) => {
        if (!el) return false;
        const style = window.getComputedStyle(el);
        if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') {
            return false;
        }
        const rect = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
        return Boolean(
            el.offsetParent !== null
            || style.position === 'fixed'
            || (rect && rect.width > 0 && rect.height > 0)
        );
    };
    const hasChallenge = Array.from(
        document.querySelectorAll("iframe[src*='challenges.cloudflare.com'], .cf-turnstile")
    ).some(isVisible) || Boolean(document.querySelector("[name='cf-turnstile-response']"));
    if (hasChallenge) return false;

    const text = String(document.body.innerText || '').replace(/\s+/g, ' ').trim();
    const lower = text.toLowerCase();
    if (!text) return false;
    const errorMarkers = [
        '502 bad gateway',
        '503 service unavailable',
        '504 gateway timeout',
        '403 forbidden',
        'access denied',
        'verify you are human',
        'verification required',
        'attention required',
        'just a moment',
        'checking your browser',
        'challenges.cloudflare.com',
        'cf-chl',
    ];
    if (errorMarkers.some((m) => lower.includes(m))) {
        return false;
    }
    const portalMarkers = [
        'ค้นหาประกาศ',
        'ประกาศจัดซื้อจัดจ้าง',
        'จัดซื้อจัดจ้างภาครัฐ',
        'กรมบัญชีกลาง',
        'e-gp',
        'gprocurement',
    ];
    if (portalMarkers.some((m) => lower.includes(m))) {
        return true;
    }
    const hasPortalLink = Array.from(
        document.querySelectorAll(
            "a[href*='announcement'], a[href*='egp-agpc'], a[href*='procmain']"
        )
    ).some(isVisible);
    return hasPortalLink;
}"""

_LOADING_ONLY_RE = re.compile(
    r"^(?:loading(?:\.{0,3})?|please wait(?:\.{0,3})?|กำลังโหลด(?:\.{0,3})?|"
    r"กำลังประมวลผล(?:\.{0,3})?|กรุณารอสักครู่(?:\.{0,3})?)$",
    re.IGNORECASE,
)

_PORTAL_TEXT_MARKERS = (
    "ค้นหาประกาศ",
    "ประกาศจัดซื้อจัดจ้าง",
    "จัดซื้อจัดจ้างภาครัฐ",
    "กรมบัญชีกลาง",
    "e-gp",
    "gprocurement",
)

_CF_INTERSTITIAL_MARKERS = (
    "just a moment",
    "checking your browser",
    "verify you are human",
    "verification required",
    "attention required",
    "challenges.cloudflare.com",
    "cf-chl",
    "cloudflare",
    "turnstile",
)


def has_cloudflare_interstitial_text(body_text: str | None) -> bool:
    """Return True when body text matches a Cloudflare/Turnstile interstitial.

    Callers MUST gate this against procurement control/results absence so a
    legitimate tender title mentioning Cloudflare/Turnstile is never flagged.
    """
    normalized = re.sub(r"\s+", " ", str(body_text or "")).strip().casefold()
    if not normalized:
        return False
    return any(marker in normalized for marker in _CF_INTERSTITIAL_MARKERS)


def probe_site_error_toast(page: object) -> bool | None:
    """Side-effect-free toast probe distinguishing True, False, and probe failure (None)."""
    evaluate = getattr(page, "evaluate", None)
    if not callable(evaluate):
        return False
    try:
        return bool(evaluate(_SITE_ERROR_TOAST_JS))
    except Exception:
        return None


def probe_blank_spa_shell(page: object) -> bool | None:
    """Side-effect-free probe returning True for blank/loading SPA shells, None on probe error."""
    evaluate = getattr(page, "evaluate", None)
    if callable(evaluate):
        try:
            # Check via JS; note some unit fakes inspect script text for 'blank'/'loading'
            return bool(evaluate(_BLANK_SPA_SHELL_JS))
        except Exception:
            return None
    inner_text = getattr(page, "inner_text", None)
    if callable(inner_text):
        try:
            text = re.sub(r"\s+", " ", str(inner_text("body") or "")).strip()
        except Exception:
            return None
        return (not text) or bool(_LOADING_ONLY_RE.match(text))
    return False


def probe_landing_page_ready(page: object) -> bool | None:
    """Positive stage-specific readiness probe for e-GP landing/portal pages.

    Returns True only with positive portal evidence and no toast/blank shell/challenge,
    False when not ready, and None when DOM evaluation fails.
    """
    toast_state = probe_site_error_toast(page)
    if toast_state is None:
        return None
    if toast_state is True:
        return False

    blank_state = probe_blank_spa_shell(page)
    if blank_state is None:
        return None
    if blank_state is True:
        return False

    evaluate = getattr(page, "evaluate", None)
    if callable(evaluate):
        try:
            return bool(evaluate(_LANDING_PAGE_READY_JS))
        except Exception:
            return None
    inner_text = getattr(page, "inner_text", None)
    if callable(inner_text):
        try:
            text = re.sub(r"\s+", " ", str(inner_text("body") or "")).strip().casefold()
        except Exception:
            return None
        if not text or has_cloudflare_interstitial_text(text):
            return False
        return any(marker in text for marker in _PORTAL_TEXT_MARKERS)
    return False


def has_site_error_toast(page) -> bool:
    return probe_site_error_toast(page) is True


def clear_site_error_toast(page) -> bool:
    try:
        closed = page.evaluate(
            r"""() => {
                const compact = (value) => (value || '').replace(/\s+/g, '');
                const isVisible = (el) => {
                    if (!el) return false;
                    const style = window.getComputedStyle(el);
                    return style.display !== 'none'
                        && style.visibility !== 'hidden'
                        && style.opacity !== '0'
                        && (el.offsetParent !== null || style.position === 'fixed');
                };
                const matchesToast = (el) => {
                    const text = compact(el.textContent || '');
                    return text.includes('ระบบเกิดข้อผิดพลาด')
                        && text.includes('กรุณาตรวจสอบ');
                };
                const candidates = Array.from(
                    document.querySelectorAll(
                        '[role="alert"], .toast, .alert, .toast-error, .swal2-popup'
                    )
                ).filter(isVisible);
                const toast = candidates.find(matchesToast);
                if (!toast) return false;
                const closeSelectors = [
                    '.toast-close-button',
                    '.close',
                    '[aria-label*="close" i]',
                    '[aria-label*="ปิด"]',
                    'button',
                ];
                for (const selector of closeSelectors) {
                    const button = toast.querySelector(selector);
                    if (button && isVisible(button)) {
                        button.click();
                        return true;
                    }
                }
                return false;
            }"""
        )
        if closed:
            time.sleep(0.3)
        return bool(closed)
    except Exception:
        return False
