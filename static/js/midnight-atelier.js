/**
 * ============================================================================
 * GROWWPARK - MIDNIGHT ATELIER CORE INTERACTION ENGINE
 * ============================================================================
 * Handles:
 *  - Collapsible desktop sidebar rail + persisted state + tooltips
 *  - Mobile/tablet navigation drawer + keyboard Escape handling
 *  - Sidebar scroll restoration
 *  - Live synchronized clock
 *  - Accessible button loading feedback on form submissions
 *  - Lucide icon initialization + MutationObserver for dynamic updates
 *  - Chart.js Midnight Atelier palette & typography defaults
 *  - Lightweight alert auto-dismiss (preserves error alerts)
 * ============================================================================
 */
(function () {
    'use strict';

    // Enforce Midnight Atelier dark theme attribute immediately
    document.documentElement.setAttribute('data-bs-theme', 'dark');
    document.documentElement.setAttribute('data-atelier-theme', 'midnight');

    // ------------------------------------------------------------------------
    // 1. LUCIDE ICONS INITIALIZATION (RE-ENTRANCY & OBSERVER SAFE)
    // ------------------------------------------------------------------------
    let isRenderingIcons = false;
    let iconObserver = null;
    let pendingIconFrame = null;

    function initLucideIcons(root) {
        if (isRenderingIcons) return;
        const target = root || document;
        if (!target.querySelector || !target.querySelector('i[data-lucide]')) return;
        if (window.lucide && typeof window.lucide.createIcons === 'function') {
            isRenderingIcons = true;
            try {
                window.lucide.createIcons({
                    attrs: {
                        'stroke-width': '1.75'
                    },
                    root: target
                });
                if (iconObserver && typeof iconObserver.takeRecords === 'function') {
                    iconObserver.takeRecords();
                }
            } catch (e) {
            } finally {
                isRenderingIcons = false;
            }
        }
    }
    window.initLucideIcons = initLucideIcons;

    // ------------------------------------------------------------------------
    // 2. CHART.JS MIDNIGHT ATELIER THEME HELPER
    // ------------------------------------------------------------------------
    window.MidnightAtelierCharts = {
        palette: {
            teal: '#24534E',
            tealLight: '#498A83',
            copper: '#B77B60',
            mauve: '#A99AA9',
            sage: '#A5B5A2',
            info: '#83A9BE',
            warning: '#D9A45B',
            error: '#D87979',
            grid: 'rgba(73, 64, 79, 0.45)',
            text: '#C5B9C9',
            porcelain: '#F6F0E8',
            tooltipBg: '#191520',
            tooltipBorder: '#49404F'
        },
        applyDefaults: function () {
            if (!window.Chart || !window.Chart.defaults) return;
            const c = window.Chart;
            c.defaults.color = '#C5B9C9';
            c.defaults.borderColor = 'rgba(73, 64, 79, 0.45)';
            c.defaults.font.family = "'Inter', system-ui, sans-serif";
            c.defaults.font.size = 12;
            if (c.defaults.plugins && c.defaults.plugins.legend && c.defaults.plugins.legend.labels) {
                c.defaults.plugins.legend.labels.color = '#C5B9C9';
                c.defaults.plugins.legend.labels.usePointStyle = true;
                c.defaults.plugins.legend.labels.padding = 16;
            }
            if (c.defaults.plugins && c.defaults.plugins.tooltip) {
                c.defaults.plugins.tooltip.backgroundColor = '#191520';
                c.defaults.plugins.tooltip.titleColor = '#F6F0E8';
                c.defaults.plugins.tooltip.bodyColor = '#C5B9C9';
                c.defaults.plugins.tooltip.borderColor = '#49404F';
                c.defaults.plugins.tooltip.borderWidth = 1;
                c.defaults.plugins.tooltip.padding = 10;
                c.defaults.plugins.tooltip.cornerRadius = 10;
            }
        }
    };

    // ------------------------------------------------------------------------
    // 3. SIDEBAR COLLAPSE, TOOLTIPS & DRAWER CONTROLS
    // ------------------------------------------------------------------------
    function initSidebarControls() {
        const sidebar = document.getElementById('sidebar') || document.getElementById('chefSidebar');
        const backdrop = document.getElementById('sidebarBackdrop') || document.getElementById('chefSidebarBackdrop');
        const toggleBtn = document.getElementById('sidebarToggle') || document.getElementById('chefSidebarToggle');
        const closeBtn = document.getElementById('sidebarCloseBtn');
        const collapseBtn = document.getElementById('sidebarCollapseBtn');

        // Restore desktop collapsed state
        try {
            if (window.innerWidth >= 992 && localStorage.getItem('ma-sidebar-collapsed') === '1') {
                document.body.classList.add('ma-sidebar-collapsed');
            }
        } catch (e) {}

        function syncTooltips() {
            if (!window.bootstrap || !window.bootstrap.Tooltip || !sidebar) return;
            const isCollapsed = document.body.classList.contains('ma-sidebar-collapsed') && window.innerWidth >= 992;
            sidebar.querySelectorAll('a[data-ma-tooltip]').forEach(function (link) {
                const existing = bootstrap.Tooltip.getInstance(link);
                if (isCollapsed) {
                    if (!existing) {
                        new bootstrap.Tooltip(link, {
                            title: link.getAttribute('data-ma-tooltip'),
                            placement: 'right',
                            trigger: 'hover focus',
                            container: 'body'
                        });
                    }
                } else if (existing) {
                    existing.dispose();
                }
            });
        }

        if (collapseBtn) {
            collapseBtn.addEventListener('click', function () {
                document.body.classList.toggle('ma-sidebar-collapsed');
                const collapsed = document.body.classList.contains('ma-sidebar-collapsed');
                collapseBtn.setAttribute('aria-expanded', String(!collapsed));
                try {
                    localStorage.setItem('ma-sidebar-collapsed', collapsed ? '1' : '0');
                } catch (e) {}
                syncTooltips();
            });
        }

        function openDrawer() {
            if (sidebar) {
                sidebar.scrollTop = 0;
                sidebar.classList.add('show');
            }
            if (backdrop) backdrop.classList.add('show');
        }

        function closeDrawer() {
            if (sidebar) sidebar.classList.remove('show');
            if (backdrop) backdrop.classList.remove('show');
        }

        if (toggleBtn && !toggleBtn.hasAttribute('onclick')) {
            toggleBtn.addEventListener('click', function (e) {
                e.stopPropagation();
                if (sidebar && sidebar.classList.contains('show')) {
                    closeDrawer();
                } else {
                    openDrawer();
                }
            });
        }

        if (closeBtn) {
            closeBtn.addEventListener('click', function (e) {
                e.stopPropagation();
                closeDrawer();
            });
        }

        if (backdrop && !backdrop.hasAttribute('onclick')) {
            backdrop.addEventListener('click', closeDrawer);
        }

        document.addEventListener('keydown', function (e) {
            if (e.key === 'Escape' && sidebar && sidebar.classList.contains('show')) {
                closeDrawer();
            }
        });

        // Sidebar scroll persistence (desktop only; mobile drawer starts at top cleanly)
        if (sidebar) {
            const storageKey = sidebar.id === 'chefSidebar' ? 'rms_chef_sidebar_scroll' : 'rms_sidebar_scroll';
            function restoreScroll() {
                if (window.innerWidth < 992) {
                    sidebar.scrollTop = 0;
                    return;
                }
                try {
                    const saved = sessionStorage.getItem(storageKey);
                    if (saved !== null && saved !== '') {
                        sidebar.scrollTop = parseInt(saved, 10);
                    } else {
                        const active = sidebar.querySelector('a.active');
                        if (active) active.scrollIntoView({ block: 'center', inline: 'nearest' });
                    }
                } catch (e) {}
            }
            restoreScroll();
            window.addEventListener('load', restoreScroll);

            let t;
            sidebar.addEventListener('scroll', function () {
                clearTimeout(t);
                t = setTimeout(function () {
                    try { sessionStorage.setItem(storageKey, sidebar.scrollTop); } catch (e) {}
                }, 50);
            }, { passive: true });

            sidebar.querySelectorAll('a').forEach(function (link) {
                link.addEventListener('click', function (e) {
                    if (link.getAttribute('data-bs-toggle') || (link.getAttribute('href') || '').startsWith('#')) {
                        return;
                    }
                    try { sessionStorage.setItem(storageKey, sidebar.scrollTop); } catch (e) {}
                    if (link.href) {
                        const cur = window.location.href.split('#')[0].replace(/\/+$/, '');
                        const nxt = link.href.split('#')[0].replace(/\/+$/, '');
                        if (cur === nxt) {
                            e.preventDefault();
                            return;
                        }
                    }
                    if (window.innerWidth < 992) closeDrawer();
                });
            });
        }

        syncTooltips();
        window.addEventListener('resize', syncTooltips);
    }

    // ------------------------------------------------------------------------
    // 4. LIVE CLOCK & NAVBAR HEIGHT TRACKING
    // ------------------------------------------------------------------------
    function updateLiveTime() {
        const now = new Date();
        const formatted = now.toLocaleDateString(undefined, { weekday: 'short', month: 'short', day: 'numeric' }) +
            ' · ' + now.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
        const timeEl = document.getElementById('liveTime');
        const timeElMob = document.getElementById('liveTimeMobile');
        if (timeEl) timeEl.textContent = formatted;
        if (timeElMob) timeElMob.textContent = formatted;
    }

    function updateTopNavbarHeight() {
        const navbar = document.querySelector('.top-navbar') || document.querySelector('.chef-topbar');
        if (navbar) {
            document.documentElement.style.setProperty('--top-navbar-height', navbar.offsetHeight + 'px');
            document.documentElement.style.setProperty('--chef-topbar-height', navbar.offsetHeight + 'px');
        }
    }

    // ------------------------------------------------------------------------
    // 5. FORM SUBMIT LOADING INDICATOR & ALERT AUTO-DISMISS
    // ------------------------------------------------------------------------
    function attachFormLoadingStates() {
        document.addEventListener('submit', function (e) {
            const form = e.target;
            if (!form || form.dataset.noLoading === 'true') return;
            if (form.target === '_blank') return;
            const submitBtn = e.submitter || form.querySelector('button[type="submit"]:not([disabled])');
            if (!submitBtn || submitBtn.dataset.noLoading === 'true') return;
            if (submitBtn.classList.contains('is-loading')) return;

            setTimeout(function () {
                if (e.defaultPrevented) return;
                submitBtn.classList.add('is-loading');
                submitBtn.setAttribute('aria-busy', 'true');
                setTimeout(function () {
                    submitBtn.classList.remove('is-loading');
                    submitBtn.removeAttribute('aria-busy');
                }, 6000);
            }, 0);
        });

        window.addEventListener('pageshow', function () {
            document.querySelectorAll('.btn.is-loading').forEach(function (btn) {
                btn.classList.remove('is-loading');
                btn.removeAttribute('aria-busy');
            });
        });
    }

    const AUTO_DISMISS_SELECTOR = [
        '.messages .alert:not([data-keep])',
        '.alert.alert-dismissible:not([data-keep])',
        '[role="alert"].alert-dismissible:not([data-keep])',
        '.alert[data-auto-dismiss]:not([data-keep])',
        '.alert:has(.btn-close):not([data-keep])',
        '.alert-success:not([data-keep])',
        '.alert-info:not([data-keep])',
        'form .alert-danger:not([data-keep])',
        '#formErrorSummary:not([data-keep])',
        '.alert-danger[role="alert"]:not([data-keep])'
    ].join(', ');

    function dismissAlertElement(alert) {
        if (!alert || !alert.parentNode) return;
        if (alert.dataset.hideOnly === 'true') {
            alert.style.transition = 'opacity 0.25s ease, transform 0.25s ease';
            alert.style.opacity = '0';
            alert.style.transform = 'translateY(-4px)';
            setTimeout(function () {
                alert.classList.add('d-none');
                alert.classList.remove('show');
                alert.style.opacity = '';
                alert.style.transform = '';
                delete alert.dataset.autoDismissAttached;
            }, 250);
            return;
        }
        alert.style.transition = 'opacity 0.25s ease, transform 0.25s ease';
        alert.style.opacity = '0';
        alert.style.transform = 'translateY(-4px)';
        setTimeout(function () {
            if (window.bootstrap && bootstrap.Alert) {
                try {
                    bootstrap.Alert.getOrCreateInstance(alert).close();
                    return;
                } catch (err) {}
            }
            if (alert.parentNode) alert.remove();
        }, 250);
    }

    function autoDismissAlerts() {
        const alerts = document.querySelectorAll(AUTO_DISMISS_SELECTOR);
        alerts.forEach(function (alert) {
            if (alert.classList.contains('d-none')) return;
            if (alert.dataset.autoDismissAttached) return;
            alert.dataset.autoDismissAttached = 'true';
            const customDelay = parseInt(alert.dataset.autoDismiss || '1000', 10);
            const delayMs = Number.isFinite(customDelay) && customDelay >= 0 ? customDelay : 1000;
            setTimeout(function () {
                dismissAlertElement(alert);
            }, delayMs);
        });
    }

    function nodeContains(el, selector) {
        if (!el || el.nodeType !== 1) return false;
        return (el.matches && el.matches(selector)) || (el.querySelector && Boolean(el.querySelector(selector)));
    }

    // ------------------------------------------------------------------------
    // 6. BOOTSTRAP INITIALIZATION
    // ------------------------------------------------------------------------
    document.addEventListener('DOMContentLoaded', function () {
        initLucideIcons();
        window.MidnightAtelierCharts.applyDefaults();
        initSidebarControls();
        updateLiveTime();
        setInterval(updateLiveTime, 30000);
        updateTopNavbarHeight();
        window.addEventListener('resize', updateTopNavbarHeight);
        attachFormLoadingStates();
        autoDismissAlerts();

        if (window.MutationObserver) {
            iconObserver = new MutationObserver(function (mutations) {
                if (isRenderingIcons) return;
                let needsIcons = false;
                let needsAlerts = false;
                for (let i = 0; i < mutations.length; i++) {
                    const m = mutations[i];
                    if (m.type === 'attributes' && m.target && m.target.nodeType === 1) {
                        if (nodeContains(m.target, AUTO_DISMISS_SELECTOR) && !m.target.classList.contains('d-none')) {
                            needsAlerts = true;
                        }
                        continue;
                    }
                    const added = m.addedNodes;
                    for (let j = 0; j < added.length; j++) {
                        const n = added[j];
                        if (n.nodeType !== 1) continue;
                        if (!needsIcons && nodeContains(n, 'i[data-lucide]')) needsIcons = true;
                        if (!needsAlerts && nodeContains(n, AUTO_DISMISS_SELECTOR)) needsAlerts = true;
                    }
                    if (needsIcons && needsAlerts) break;
                }
                if (needsAlerts) autoDismissAlerts();
                if (needsIcons && !pendingIconFrame) {
                    pendingIconFrame = requestAnimationFrame(function () {
                        pendingIconFrame = null;
                        initLucideIcons();
                    });
                }
            });
            iconObserver.observe(document.body, {
                childList: true,
                subtree: true,
                attributes: true,
                attributeFilter: ['class']
            });
        }
    });
})();
