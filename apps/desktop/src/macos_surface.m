#import <AppKit/AppKit.h>
#import <objc/message.h>
#include "YogurtSurfaceTokens.h"

static NSString *const kSourdoughAppearanceDefaultsKey = @"ai.openboa.sourdough.appearance";

static __weak NSWindow *gMainWindow = nil;
static __weak NSView *gMainWebView = nil;
static NSEvent *gLastMouseDownEvent = nil;
static NSTimeInterval gLastMouseDownTime = 0;
static id gMouseMonitor = nil;
static BOOL gObserversInstalled = NO;

static NSView *findWebViewInView(NSView *view) {
    if (!view) return nil;
    Class wkClass = NSClassFromString(@"WKWebView");
    if (wkClass && [view isKindOfClass:wkClass]) {
        return view;
    }
    for (NSView *sub in view.subviews) {
        NSView *found = findWebViewInView(sub);
        if (found) return found;
    }
    return nil;
}

static NSWindow *resolveMainWindow(void) {
    if (gMainWindow) return gMainWindow;
    for (NSWindow *win in [NSApp windows]) {
        if (findWebViewInView(win.contentView)) {
            gMainWindow = win;
            return win;
        }
    }
    if ([NSApp windows].count > 0) {
        gMainWindow = [NSApp windows].firstObject;
    }
    return gMainWindow;
}

static NSView *resolveMainWebView(NSWindow *win) {
    if (gMainWebView) return gMainWebView;
    if (!win) win = resolveMainWindow();
    if (!win) return nil;
    gMainWebView = findWebViewInView(win.contentView);
    return gMainWebView;
}

static void applyWindowColors(NSWindow *win, int mode) {
    if (!win) return;
    NSAppearance *targetAppearance = nil;
    BOOL isDark = NO;
    if (mode == 1) {
        targetAppearance = [NSAppearance appearanceNamed:NSAppearanceNameAqua];
        isDark = NO;
    } else if (mode == 2) {
        targetAppearance = [NSAppearance appearanceNamed:NSAppearanceNameDarkAqua];
        isDark = YES;
    } else {
        NSAppearanceName best = [NSApp.effectiveAppearance bestMatchFromAppearancesWithNames:@[
            NSAppearanceNameAqua,
            NSAppearanceNameDarkAqua,
        ]];
        isDark = [best isEqualToString:NSAppearanceNameDarkAqua];
    }

    [NSApp setAppearance:targetAppearance];
    [win setAppearance:targetAppearance];
    // Match calibrated Yogurt 1.0 --yg-z-ground (#1A1A1F Dark / #F3F3F6 Light) via YogurtSurfaceTokens.h so resize/first-paint never flashes.
    win.backgroundColor = isDark
        ? [NSColor colorWithSRGBRed:YOGURT_NEUTRAL_Z_GROUND_DARK_R
                              green:YOGURT_NEUTRAL_Z_GROUND_DARK_G
                               blue:YOGURT_NEUTRAL_Z_GROUND_DARK_B
                              alpha:1.0]
        : [NSColor colorWithSRGBRed:YOGURT_NEUTRAL_Z_GROUND_LIGHT_R
                              green:YOGURT_NEUTRAL_Z_GROUND_LIGHT_G
                               blue:YOGURT_NEUTRAL_Z_GROUND_LIGHT_B
                              alpha:1.0];
}

static NSString *buildChromeMetricsJS(NSWindow *win) {
    if (!win || !win.contentView) return @"";
    BOOL isFullScreen = (win.styleMask & NSWindowStyleMaskFullScreen) != 0;
    CGFloat tlMaxX = isFullScreen ? 0.0 : 79.0;
    CGFloat tlMidY = 26.0;
    CGFloat titlebarH = 52.0;

    NSView *cv = win.contentView;
    CGFloat layoutTop = cv.bounds.size.height - NSMaxY(win.contentLayoutRect);
    if (layoutTop >= 36.0 && layoutTop <= 72.0) {
        titlebarH = layoutTop;
    }

    if (!isFullScreen) {
        NSButton *zoomBtn = [win standardWindowButton:NSWindowZoomButton];
        NSButton *closeBtn = [win standardWindowButton:NSWindowCloseButton];
        if (zoomBtn) {
            NSRect rWin = [zoomBtn convertRect:zoomBtn.bounds toView:nil];
            NSRect rCv = [cv convertRect:rWin fromView:nil];
            tlMaxX = NSMaxX(rCv);
            tlMidY = cv.bounds.size.height - NSMidY(rCv);
        } else if (closeBtn) {
            NSRect rWin = [closeBtn convertRect:closeBtn.bounds toView:nil];
            NSRect rCv = [cv convertRect:rWin fromView:nil];
            tlMidY = cv.bounds.size.height - NSMidY(rCv);
        }
    }

    return [NSString stringWithFormat:
        @"(function(){var d=document.documentElement,r=d.style;"
        @"window.__SOURDOUGH_DESKTOP__=true;d.dataset.sdDesktop='true';"
        @"r.setProperty('--sd-tl-max-x','%.1fpx');"
        @"r.setProperty('--sd-tl-mid-y','%.1fpx');"
        @"r.setProperty('--sd-titlebar-h','%.1fpx');"
        @"d.dataset.fullscreen='%@';"
        @"window.dispatchEvent(new Event('sourdough:desktop-chrome'));})();",
        tlMaxX, tlMidY, titlebarH, isFullScreen ? @"true" : @"false"];
}

static void evalJSOnWebView(NSView *wv, NSString *js) {
    if (!wv || js.length == 0) return;
    SEL evalSel = NSSelectorFromString(@"evaluateJavaScript:completionHandler:");
    if ([wv respondsToSelector:evalSel]) {
        ((void (*)(id, SEL, NSString *, id))objc_msgSend)(wv, evalSel, js, nil);
    }
}

static void pushChromeMetrics(NSWindow *win) {
    NSView *wv = resolveMainWebView(win);
    if (!win || !wv) return;
    evalJSOnWebView(wv, buildChromeMetricsJS(win));
}

static void installObserversIfNeeded(NSWindow *win) {
    if (gObserversInstalled || !win) return;
    gObserversInstalled = YES;

    gMouseMonitor = [NSEvent addLocalMonitorForEventsMatchingMask:NSEventMaskLeftMouseDown
                                                          handler:^NSEvent *(NSEvent *event) {
        if (event.window == resolveMainWindow()) {
            gLastMouseDownEvent = event;
            gLastMouseDownTime = [[NSProcessInfo processInfo] systemUptime];
        }
        return event;
    }];

    NSNotificationCenter *nc = [NSNotificationCenter defaultCenter];
    NSArray<NSNotificationName> *names = @[
        NSWindowDidResizeNotification,
        NSWindowDidEnterFullScreenNotification,
        NSWindowDidExitFullScreenNotification,
        NSWindowDidBecomeKeyNotification,
    ];
    for (NSNotificationName name in names) {
        [nc addObserverForName:name
                        object:win
                         queue:[NSOperationQueue mainQueue]
                    usingBlock:^(NSNotification *note) {
            NSWindow *w = (NSWindow *)note.object;
            pushChromeMetrics(w);
        }];
    }
}

static void applySourdoughAppIcon(void) {
    NSImage *icon = [NSImage imageWithSize:NSMakeSize(512.0, 512.0)
                                   flipped:YES
                            drawingHandler:^BOOL(NSRect dstRect) {
        (void)dstRect;
        // Native macOS rounded squircle tile with studio warm-paper surface
        NSRect tile = NSMakeRect(42.0, 42.0, 428.0, 428.0);
        NSBezierPath *squircle = [NSBezierPath bezierPathWithRoundedRect:tile xRadius:96.0 yRadius:96.0];
        [[NSColor colorWithSRGBRed:YOGURT_PAPER_Z_RAISED_LIGHT_R
                             green:YOGURT_PAPER_Z_RAISED_LIGHT_G
                              blue:YOGURT_PAPER_Z_RAISED_LIGHT_B
                             alpha:1.0] setFill];
        [squircle fill];
        [[NSColor colorWithSRGBRed:0.0392 green:0.0392 blue:0.0510 alpha:0.08] setStroke];
        [squircle setLineWidth:3.0];
        [squircle stroke];

        // Scale canonical 64x64 Sourdough loaf geometry into the squircle center
        NSGraphicsContext *ctx = [NSGraphicsContext currentContext];
        [ctx saveGraphicsState];
        NSAffineTransform *xf = [NSAffineTransform transform];
        [xf translateXBy:86.0 yBy:86.0];
        [xf scaleBy:5.3125]; // 340 / 64
        [xf concat];

        // Heel (#75551E)
        NSBezierPath *heel = [NSBezierPath bezierPath];
        [heel moveToPoint:NSMakePoint(4.2, 40.9)];
        [heel curveToPoint:NSMakePoint(24.9, 16.6) controlPoint1:NSMakePoint(4.1, 32.7) controlPoint2:NSMakePoint(13.7, 22.4)];
        [heel curveToPoint:NSMakePoint(54.5, 17.3) controlPoint1:NSMakePoint(36.8, 10.4) controlPoint2:NSMakePoint(47.4, 11.1)];
        [heel curveToPoint:NSMakePoint(57.6, 39.3) controlPoint1:NSMakePoint(61.1, 23.1) controlPoint2:NSMakePoint(62.0, 31.6)];
        [heel curveToPoint:NSMakePoint(28.8, 55.0) controlPoint1:NSMakePoint(52.9, 47.4) controlPoint2:NSMakePoint(42.8, 51.9)];
        [heel curveToPoint:NSMakePoint(4.2, 43.8) controlPoint1:NSMakePoint(15.0, 58.0) controlPoint2:NSMakePoint(5.2, 52.6)];
        [heel closePath];
        [[NSColor colorWithSRGBRed:0.4588 green:0.3333 blue:0.1176 alpha:1.0] setFill];
        [heel fill];

        // Crust (#C4A569)
        NSBezierPath *crust = [NSBezierPath bezierPath];
        [crust moveToPoint:NSMakePoint(4.2, 40.9)];
        [crust curveToPoint:NSMakePoint(24.4, 15.1) controlPoint1:NSMakePoint(4.1, 32.7) controlPoint2:NSMakePoint(13.0, 21.4)];
        [crust curveToPoint:NSMakePoint(54.5, 15.4) controlPoint1:NSMakePoint(36.4, 8.5) controlPoint2:NSMakePoint(48.1, 9.0)];
        [crust curveToPoint:NSMakePoint(54.3, 27.7) controlPoint1:NSMakePoint(58.8, 19.7) controlPoint2:NSMakePoint(58.4, 24.3)];
        [crust curveToPoint:NSMakePoint(42.9, 36.7) controlPoint1:NSMakePoint(50.3, 31.0) controlPoint2:NSMakePoint(47.0, 31.3)];
        [crust curveToPoint:NSMakePoint(26.8, 44.4) controlPoint1:NSMakePoint(39.1, 41.7) controlPoint2:NSMakePoint(33.4, 42.5)];
        [crust curveToPoint:NSMakePoint(11.1, 48.6) controlPoint1:NSMakePoint(19.7, 46.6) controlPoint2:NSMakePoint(16.8, 49.3)];
        [crust curveToPoint:NSMakePoint(4.2, 40.9) controlPoint1:NSMakePoint(6.6, 48.1) controlPoint2:NSMakePoint(4.3, 45.5)];
        [crust closePath];
        [[NSColor colorWithSRGBRed:0.7686 green:0.6471 blue:0.4118 alpha:1.0] setFill];
        [crust fill];

        // Score (#F1E7CC)
        NSBezierPath *score = [NSBezierPath bezierPath];
        [score moveToPoint:NSMakePoint(11.0, 40.5)];
        [score curveToPoint:NSMakePoint(27.4, 26.9) controlPoint1:NSMakePoint(16.0, 34.4) controlPoint2:NSMakePoint(21.4, 33.1)];
        [score curveToPoint:NSMakePoint(49.6, 16.9) controlPoint1:NSMakePoint(35.0, 19.2) controlPoint2:NSMakePoint(41.6, 15.5)];
        [score curveToPoint:NSMakePoint(33.1, 29.1) controlPoint1:NSMakePoint(42.2, 19.5) controlPoint2:NSMakePoint(39.7, 22.5)];
        [score curveToPoint:NSMakePoint(11.0, 40.5) controlPoint1:NSMakePoint(26.3, 36.0) controlPoint2:NSMakePoint(19.1, 35.8)];
        [score closePath];
        [[NSColor colorWithSRGBRed:0.9451 green:0.9059 blue:0.8000 alpha:1.0] setFill];
        [score fill];

        [ctx restoreGraphicsState];
        return YES;
    }];
    if (icon) {
        [NSApp setApplicationIconImage:icon];
    }
}

void sourdough_macos_configure_surface(void) {
    void (^work)(void) = ^{
        applySourdoughAppIcon();
        NSWindow *win = resolveMainWindow();
        if (!win) return;

        // Keep unified toolbar height at a crisp 52pt icon-only chrome bar.
        if (win.toolbar) {
            win.toolbar.displayMode = NSToolbarDisplayModeIconOnly;
        }
        win.titlebarAppearsTransparent = YES;
        win.titleVisibility = NSWindowTitleHidden;

        // Restore saved appearance before initial frame paint to avoid theme flash.
        NSString *saved = [[NSUserDefaults standardUserDefaults] stringForKey:kSourdoughAppearanceDefaultsKey];
        int initialMode = 0;
        if ([saved isEqualToString:@"light"]) {
            initialMode = 1;
        } else if ([saved isEqualToString:@"dark"]) {
            initialMode = 2;
        }
        applyWindowColors(win, initialMode);

        NSView *wv = resolveMainWebView(win);
        if (wv) {
            SEL cfgSel = NSSelectorFromString(@"configuration");
            id config = [wv respondsToSelector:cfgSel]
                ? ((id (*)(id, SEL))objc_msgSend)(wv, cfgSel)
                : nil;
            SEL prefsSel = NSSelectorFromString(@"preferences");
            id prefs = (config && [config respondsToSelector:prefsSel])
                ? ((id (*)(id, SEL))objc_msgSend)(config, prefsSel)
                : nil;
            SEL optSel = NSSelectorFromString(@"_setUseSystemAppearance:");
            if (prefs && [prefs respondsToSelector:optSel]) {
                ((void (*)(id, SEL, BOOL))objc_msgSend)(prefs, optSel, YES);
            }

            // Inject initial chrome geometry at document end so first paint aligns with traffic lights.
            NSString *initJS = buildChromeMetricsJS(win);
            Class scriptCls = NSClassFromString(@"WKUserScript");
            SEL uccSel = NSSelectorFromString(@"userContentController");
            id ucc = (config && [config respondsToSelector:uccSel])
                ? ((id (*)(id, SEL))objc_msgSend)(config, uccSel)
                : nil;
            SEL initScriptSel = NSSelectorFromString(@"initWithSource:injectionTime:forMainFrameOnly:");
            SEL addScriptSel = NSSelectorFromString(@"addUserScript:");
            if (initJS.length > 0 && scriptCls && ucc && [ucc respondsToSelector:addScriptSel]) {
                id allocated = ((id (*)(id, SEL))objc_msgSend)(scriptCls, NSSelectorFromString(@"alloc"));
                // injectionTime = 1 (WKUserScriptInjectionTimeAtDocumentEnd)
                id script = ((id (*)(id, SEL, NSString *, NSInteger, BOOL))objc_msgSend)(
                    allocated, initScriptSel, initJS, (NSInteger)1, YES);
                if (script) {
                    ((void (*)(id, SEL, id))objc_msgSend)(ucc, addScriptSel, script);
                }
            }
        }

        installObserversIfNeeded(win);
        pushChromeMetrics(win);
    };

    if ([NSThread isMainThread]) {
        work();
    } else {
        dispatch_sync(dispatch_get_main_queue(), work);
    }
}

void sourdough_macos_set_appearance(int mode) {
    void (^work)(void) = ^{
        NSUserDefaults *defaults = [NSUserDefaults standardUserDefaults];
        if (mode == 1) {
            [defaults setObject:@"light" forKey:kSourdoughAppearanceDefaultsKey];
        } else if (mode == 2) {
            [defaults setObject:@"dark" forKey:kSourdoughAppearanceDefaultsKey];
        } else {
            [defaults removeObjectForKey:kSourdoughAppearanceDefaultsKey];
        }
        NSWindow *win = resolveMainWindow();
        applyWindowColors(win, mode);
        pushChromeMetrics(win);
    };

    if ([NSThread isMainThread]) {
        work();
    } else {
        dispatch_async(dispatch_get_main_queue(), work);
    }
}

void sourdough_macos_start_window_drag(void) {
    void (^work)(void) = ^{
        NSWindow *win = resolveMainWindow();
        if (!win) return;

        NSTimeInterval now = [[NSProcessInfo processInfo] systemUptime];
        NSEvent *ev = gLastMouseDownEvent;
        if (!ev || ev.window != win || (now - gLastMouseDownTime) > 0.25) {
            NSEvent *current = [NSApp currentEvent];
            if (current && current.window == win && current.type == NSEventTypeLeftMouseDown) {
                ev = current;
            } else {
                return;
            }
        }

        if (ev.clickCount >= 2) {
            NSString *action = [[NSUserDefaults standardUserDefaults] stringForKey:@"AppleActionOnDoubleClick"];
            if ([action isEqualToString:@"Minimize"]) {
                [win performMiniaturize:nil];
            } else if (![action isEqualToString:@"None"]) {
                [win performZoom:nil];
            }
            return;
        }

        [win performWindowDragWithEvent:ev];
    };

    if ([NSThread isMainThread]) {
        work();
    } else {
        dispatch_async(dispatch_get_main_queue(), work);
    }
}
