/**
 * ============================================================================
 * GROWWPARK - LIGHTWEIGHT COMPATIBILITY BRIDGE (CULINARY-CLICK-ENGINE)
 * ============================================================================
 * Preserves legacy global hooks without heavy click particle overlays so
 * operational POS, Kitchen, Waiter, and QR flows remain fast and focused.
 * ============================================================================
 */
(function () {
    'use strict';
    document.documentElement.setAttribute('data-bs-theme', 'dark');
    window.setCulinaryTheme = window.setCulinaryTheme || function () {};
    window.toggleCulinaryMode = window.toggleCulinaryMode || function () {};
    window.updateModeUI = window.updateModeUI || function () {};
    window.toggleClickFx = window.toggleClickFx || function () {};
    window.toggleAudioFx = window.toggleAudioFx || function () {};
})();
