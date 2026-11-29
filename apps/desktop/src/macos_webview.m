#import <Cocoa/Cocoa.h>
#import <UserNotifications/UserNotifications.h>
#import <WebKit/WebKit.h>
#include <signal.h>
#include <stdio.h>
#include <string.h>

@interface SourdoughDesktopDelegate : NSObject <
    NSApplicationDelegate,
    WKNavigationDelegate,
    WKUIDelegate,
    WKScriptMessageHandler,
    UNUserNotificationCenterDelegate>

@property (nonatomic, strong) NSWindow *window;
@property (nonatomic, strong) WKWebView *webView;
@property (nonatomic, copy) NSString *baseOrigin;
@property (nonatomic, copy) NSString *startURL;
@property (nonatomic, assign) int pinnedPort;
@property (nonatomic, copy) NSString *captureDir;
@property (nonatomic, strong) NSArray<NSDictionary *> *shots;
@property (nonatomic, assign) NSInteger shotIndex;
@property (nonatomic, assign) NSInteger capturedCount;
@property (nonatomic, assign) NSInteger failedCount;
@property (nonatomic, assign) NSInteger pollCount;
@property (nonatomic, strong) NSMutableArray<NSString *> *jsErrors;
@property (nonatomic, assign) double defaultWidth;
@property (nonatomic, assign) double defaultHeight;
@property (nonatomic, assign) BOOL observingTitle;
@property (nonatomic, assign) BOOL notificationsConfigured;
@property (nonatomic, assign) void (*onTerminateCallback)(void);
@property (nonatomic, assign) int (*onRestartCallback)(char *, size_t, char *, size_t, int *);
@property (nonatomic, assign) BOOL restarting;
@property (nonatomic, strong) dispatch_source_t sigintSource;
@property (nonatomic, strong) dispatch_source_t sigtermSource;

@end

@implementation SourdoughDesktopDelegate

- (BOOL)isAllowedPinnedURL:(NSURL *)url {
    if (url == nil) return NO;
    NSString *scheme = [url.scheme lowercaseString];
    if (![scheme isEqualToString:@"http"]) return NO;
    if (![url.host isEqualToString:@"127.0.0.1"]) return NO;
    if (url.port == nil || [url.port intValue] != self.pinnedPort) return NO;
    if (url.user != nil || url.password != nil) return NO;
    return YES;
}

- (BOOL)isSafeRelativeRoute:(NSString *)route {
    if (![route isKindOfClass:[NSString class]] || route.length == 0) return NO;
    if (![route hasPrefix:@"/"]) return NO;
    if ([route hasPrefix:@"//"]) return NO;
    NSCharacterSet *disallowed =
        [NSCharacterSet characterSetWithCharactersInString:@"\r\n\\'\""];
    if ([route rangeOfCharacterFromSet:disallowed].location != NSNotFound) return NO;
    return YES;
}

- (NSImage *)buildSourdoughAppIcon {
    NSSize size = NSMakeSize(512.0, 512.0);
    return [NSImage imageWithSize:size
                          flipped:YES
                   drawingHandler:^BOOL(NSRect dstRect) {
        (void)dstRect;
        CGContextRef ctx = [[NSGraphicsContext currentContext] CGContext];
        if (ctx == NULL) return NO;

        // macOS Dock rounded-square tile with crisp ivory canvas and soft elevation shadow.
        NSRect tileRect = NSMakeRect(50.0, 50.0, 412.0, 412.0);
        NSBezierPath *tile = [NSBezierPath bezierPathWithRoundedRect:tileRect
                                                             xRadius:92.0
                                                             yRadius:92.0];
        [NSGraphicsContext saveGraphicsState];
        NSShadow *shadow = [[NSShadow alloc] init];
        shadow.shadowColor = [NSColor colorWithSRGBRed:0.0 green:0.0 blue:0.0 alpha:0.20];
        shadow.shadowOffset = NSMakeSize(0.0, -8.0);
        shadow.shadowBlurRadius = 18.0;
        [shadow set];
        [[NSColor colorWithSRGBRed:0.980 green:0.973 blue:0.957 alpha:1.0] setFill];
        [tile fill];
        [NSGraphicsContext restoreGraphicsState];

        [[NSColor colorWithSRGBRed:0.459 green:0.333 blue:0.118 alpha:0.16] setStroke];
        tile.lineWidth = 2.0;
        [tile stroke];

        // Canonical Sourdough loaf mark (viewBox 0 0 64 64) optically centered inside the tile.
        CGContextSaveGState(ctx);
        CGFloat scale = 5.15;
        CGContextTranslateCTM(ctx, 256.0 - 33.05 * scale, 256.0 - 33.5 * scale);
        CGContextScaleCTM(ctx, scale, scale);

        // Even-odd contour clip matching the canonical sourdough.svg mask.
        CGMutablePathRef clipPath = CGPathCreateMutable();
        CGPathAddRect(clipPath, NULL, CGRectMake(0.0, 0.0, 64.0, 64.0));
        CGPathMoveToPoint(clipPath, NULL, 24.9, 5.9);
        CGPathAddLineToPoint(clipPath, NULL, 31.7, 5.9);
        CGPathAddLineToPoint(clipPath, NULL, 33.9, 11.3);
        CGPathAddCurveToPoint(clipPath, NULL, 32.7, 11.5, 32.3, 12.1, 32.1, 13.5);
        CGPathAddCurveToPoint(clipPath, NULL, 31.9, 14.7, 31.6, 15.6, 30.9, 15.8);
        CGPathAddCurveToPoint(clipPath, NULL, 30.0, 16.0, 29.4, 15.1, 29.2, 14.1);
        CGPathAddCurveToPoint(clipPath, NULL, 28.9, 13.1, 28.6, 12.8, 27.6, 13.3);
        CGPathAddLineToPoint(clipPath, NULL, 24.9, 5.9);
        CGPathCloseSubpath(clipPath);
        CGContextAddPath(ctx, clipPath);
        CGContextEOClip(ctx);
        CGPathRelease(clipPath);

        // Heel (#75551E)
        CGMutablePathRef heel = CGPathCreateMutable();
        CGPathMoveToPoint(heel, NULL, 4.2, 40.9);
        CGPathAddCurveToPoint(heel, NULL, 4.1, 32.7, 13.7, 22.4, 24.9, 16.6);
        CGPathAddCurveToPoint(heel, NULL, 36.8, 10.4, 47.4, 11.1, 54.5, 17.3);
        CGPathAddCurveToPoint(heel, NULL, 61.1, 23.1, 62.0, 31.6, 57.6, 39.3);
        CGPathAddCurveToPoint(heel, NULL, 52.9, 47.4, 42.8, 51.9, 28.8, 55.0);
        CGPathAddCurveToPoint(heel, NULL, 15.0, 58.0, 5.2, 52.6, 4.2, 43.8);
        CGPathCloseSubpath(heel);
        CGContextSetRGBFillColor(ctx, 117.0 / 255.0, 85.0 / 255.0, 30.0 / 255.0, 1.0);
        CGContextAddPath(ctx, heel);
        CGContextFillPath(ctx);
        CGPathRelease(heel);

        // Crust (#C4A569)
        CGMutablePathRef crust = CGPathCreateMutable();
        CGPathMoveToPoint(crust, NULL, 4.2, 40.9);
        CGPathAddCurveToPoint(crust, NULL, 4.1, 32.7, 13.0, 21.4, 24.4, 15.1);
        CGPathAddCurveToPoint(crust, NULL, 36.4, 8.5, 48.1, 9.0, 54.5, 15.4);
        CGPathAddCurveToPoint(crust, NULL, 58.8, 19.7, 58.4, 24.3, 54.3, 27.7);
        CGPathAddCurveToPoint(crust, NULL, 50.3, 31.0, 47.0, 31.3, 42.9, 36.7);
        CGPathAddCurveToPoint(crust, NULL, 39.1, 41.7, 33.4, 42.5, 26.8, 44.4);
        CGPathAddCurveToPoint(crust, NULL, 19.7, 46.6, 16.8, 49.3, 11.1, 48.6);
        CGPathAddCurveToPoint(crust, NULL, 6.6, 48.1, 4.3, 45.5, 4.2, 40.9);
        CGPathCloseSubpath(crust);
        CGContextSetRGBFillColor(ctx, 196.0 / 255.0, 165.0 / 255.0, 105.0 / 255.0, 1.0);
        CGContextAddPath(ctx, crust);
        CGContextFillPath(ctx);
        CGPathRelease(crust);

        // Sweeping score (#F1E7CC)
        CGMutablePathRef score = CGPathCreateMutable();
        CGPathMoveToPoint(score, NULL, 11.0, 40.5);
        CGPathAddCurveToPoint(score, NULL, 16.0, 34.4, 21.4, 33.1, 27.4, 26.9);
        CGPathAddCurveToPoint(score, NULL, 35.0, 19.2, 41.6, 15.5, 49.6, 16.9);
        CGPathAddCurveToPoint(score, NULL, 42.2, 19.5, 39.7, 22.5, 33.1, 29.1);
        CGPathAddCurveToPoint(score, NULL, 26.3, 36.0, 19.1, 35.8, 11.0, 40.5);
        CGPathCloseSubpath(score);
        CGContextSetRGBFillColor(ctx, 241.0 / 255.0, 231.0 / 255.0, 204.0 / 255.0, 1.0);
        CGContextAddPath(ctx, score);
        CGContextFillPath(ctx);
        CGPathRelease(score);

        CGContextRestoreGState(ctx);
        return YES;
    }];
}

- (void)setupMainMenu {
    NSMenu *mainMenu = [[NSMenu alloc] initWithTitle:@"MainMenu"];

    // 1. Application Menu ("Sourdough")
    NSMenuItem *appItem = [[NSMenuItem alloc] init];
    NSMenu *appMenu = [[NSMenu alloc] initWithTitle:@"Sourdough"];
    [appMenu addItemWithTitle:@"About Sourdough"
                       action:@selector(orderFrontStandardAboutPanel:)
                keyEquivalent:@""];
    [appMenu addItem:[NSMenuItem separatorItem]];
    NSMenuItem *lockItem = [[NSMenuItem alloc] initWithTitle:@"Lock Screen"
                                                      action:@selector(triggerLockScreen:)
                                               keyEquivalent:@"L"];
    lockItem.keyEquivalentModifierMask =
        NSEventModifierFlagCommand | NSEventModifierFlagShift;
    lockItem.target = self;
    [appMenu addItem:lockItem];
    [appMenu addItem:[NSMenuItem separatorItem]];
    [appMenu addItemWithTitle:@"Hide Sourdough"
                       action:@selector(hide:)
                keyEquivalent:@"h"];
    NSMenuItem *hideOthers = [[NSMenuItem alloc] initWithTitle:@"Hide Others"
                                                        action:@selector(hideOtherApplications:)
                                                 keyEquivalent:@"h"];
    hideOthers.keyEquivalentModifierMask =
        NSEventModifierFlagCommand | NSEventModifierFlagOption;
    [appMenu addItem:hideOthers];
    [appMenu addItemWithTitle:@"Show All"
                       action:@selector(unhideAllApplications:)
                keyEquivalent:@""];
    [appMenu addItem:[NSMenuItem separatorItem]];
    [appMenu addItemWithTitle:@"Quit Sourdough"
                       action:@selector(terminate:)
                keyEquivalent:@"q"];
    appItem.submenu = appMenu;
    [mainMenu addItem:appItem];

    // 2. Edit Menu (Responder-chain Undo/Redo/Cut/Copy/Paste/Select All for WKWebView)
    NSMenuItem *editItem = [[NSMenuItem alloc] init];
    NSMenu *editMenu = [[NSMenu alloc] initWithTitle:@"Edit"];
    [editMenu addItemWithTitle:@"Undo" action:@selector(undo:) keyEquivalent:@"z"];
    NSMenuItem *redoItem = [[NSMenuItem alloc] initWithTitle:@"Redo"
                                                      action:@selector(redo:)
                                               keyEquivalent:@"Z"];
    redoItem.keyEquivalentModifierMask =
        NSEventModifierFlagCommand | NSEventModifierFlagShift;
    [editMenu addItem:redoItem];
    [editMenu addItem:[NSMenuItem separatorItem]];
    [editMenu addItemWithTitle:@"Cut" action:@selector(cut:) keyEquivalent:@"x"];
    [editMenu addItemWithTitle:@"Copy" action:@selector(copy:) keyEquivalent:@"c"];
    [editMenu addItemWithTitle:@"Paste" action:@selector(paste:) keyEquivalent:@"v"];
    [editMenu addItemWithTitle:@"Select All" action:@selector(selectAll:) keyEquivalent:@"a"];
    editItem.submenu = editMenu;
    [mainMenu addItem:editItem];

    // 3. View Menu (Reload & Page Zoom)
    NSMenuItem *viewItem = [[NSMenuItem alloc] init];
    NSMenu *viewMenu = [[NSMenu alloc] initWithTitle:@"View"];
    NSMenuItem *reloadItem = [[NSMenuItem alloc] initWithTitle:@"Reload"
                                                        action:@selector(reloadPage:)
                                                 keyEquivalent:@"r"];
    reloadItem.target = self;
    [viewMenu addItem:reloadItem];
    [viewMenu addItem:[NSMenuItem separatorItem]];
    NSMenuItem *actualItem = [[NSMenuItem alloc] initWithTitle:@"Actual Size"
                                                        action:@selector(zoomActualSize:)
                                                 keyEquivalent:@"0"];
    actualItem.target = self;
    [viewMenu addItem:actualItem];
    NSMenuItem *zoomInItem = [[NSMenuItem alloc] initWithTitle:@"Zoom In"
                                                        action:@selector(zoomIn:)
                                                 keyEquivalent:@"="];
    zoomInItem.target = self;
    [viewMenu addItem:zoomInItem];
    NSMenuItem *zoomOutItem = [[NSMenuItem alloc] initWithTitle:@"Zoom Out"
                                                         action:@selector(zoomOut:)
                                                  keyEquivalent:@"-"];
    zoomOutItem.target = self;
    [viewMenu addItem:zoomOutItem];
    viewItem.submenu = viewMenu;
    [mainMenu addItem:viewItem];

    // 4. History Menu (Back / Forward)
    NSMenuItem *historyItem = [[NSMenuItem alloc] init];
    NSMenu *historyMenu = [[NSMenu alloc] initWithTitle:@"History"];
    NSMenuItem *backItem = [[NSMenuItem alloc] initWithTitle:@"Back"
                                                      action:@selector(navigateBack:)
                                               keyEquivalent:@"["];
    backItem.target = self;
    [historyMenu addItem:backItem];
    NSMenuItem *fwdItem = [[NSMenuItem alloc] initWithTitle:@"Forward"
                                                     action:@selector(navigateForward:)
                                              keyEquivalent:@"]"];
    fwdItem.target = self;
    [historyMenu addItem:fwdItem];
    historyItem.submenu = historyMenu;
    [mainMenu addItem:historyItem];

    // 5. Window Menu
    NSMenuItem *winItem = [[NSMenuItem alloc] init];
    NSMenu *winMenu = [[NSMenu alloc] initWithTitle:@"Window"];
    [winMenu addItemWithTitle:@"Minimize"
                       action:@selector(performMiniaturize:)
                keyEquivalent:@"m"];
    [winMenu addItemWithTitle:@"Zoom"
                       action:@selector(performZoom:)
                keyEquivalent:@""];
    [winMenu addItem:[NSMenuItem separatorItem]];
    [winMenu addItemWithTitle:@"Close Window"
                       action:@selector(performClose:)
                keyEquivalent:@"w"];
    winItem.submenu = winMenu;
    [mainMenu addItem:winItem];

    [NSApp setMainMenu:mainMenu];
    [NSApp setWindowsMenu:winMenu];
}

- (void)triggerLockScreen:(id)sender {
    (void)sender;
    dispatch_async(dispatch_get_main_queue(), ^{
        [self.webView evaluateJavaScript:
            @"if (typeof window.__sdLockScreen === 'function') { window.__sdLockScreen(); }"
                       completionHandler:nil];
    });
}

- (void)reloadPage:(id)sender {
    (void)sender;
    [self.webView reload];
}

- (void)zoomActualSize:(id)sender {
    (void)sender;
    self.webView.pageZoom = 1.0;
}

- (void)zoomIn:(id)sender {
    (void)sender;
    self.webView.pageZoom = MIN(2.0, self.webView.pageZoom + 0.1);
}

- (void)zoomOut:(id)sender {
    (void)sender;
    self.webView.pageZoom = MAX(0.7, self.webView.pageZoom - 0.1);
}

- (void)navigateBack:(id)sender {
    (void)sender;
    if ([self.webView canGoBack]) [self.webView goBack];
}

- (void)navigateForward:(id)sender {
    (void)sender;
    if ([self.webView canGoForward]) [self.webView goForward];
}

- (void)handleHostLockNotification:(NSNotification *)note {
    (void)note;
    [self triggerLockScreen:nil];
}

- (void)setupNativeNotificationsIfBundled {
    if (self.notificationsConfigured) return;
    if (NSBundle.mainBundle.bundleIdentifier.length == 0) return;
    @try {
        UNUserNotificationCenter *center = [UNUserNotificationCenter currentNotificationCenter];
        center.delegate = self;
        [center requestAuthorizationWithOptions:(UNAuthorizationOptionAlert | UNAuthorizationOptionSound)
                              completionHandler:^(BOOL granted, NSError *error) {
            (void)granted;
            (void)error;
        }];
        self.notificationsConfigured = YES;
    } @catch (NSException *ex) {
        (void)ex;
    }
}

- (void)postLocalNotificationTitle:(NSString *)title
                              body:(NSString *)body
                             route:(NSString *)route {
    if (NSBundle.mainBundle.bundleIdentifier.length == 0) return;
    [self setupNativeNotificationsIfBundled];
    @try {
        UNMutableNotificationContent *content = [[UNMutableNotificationContent alloc] init];
        content.title = title.length > 120 ? [title substringToIndex:120] : title;
        content.body = body.length > 280 ? [body substringToIndex:280] : body;
        content.sound = [UNNotificationSound defaultSound];
        content.userInfo = @{ @"route": route };

        NSString *ident = [[NSUUID UUID] UUIDString];
        UNNotificationRequest *req =
            [UNNotificationRequest requestWithIdentifier:ident content:content trigger:nil];
        [[UNUserNotificationCenter currentNotificationCenter] addNotificationRequest:req
                                                               withCompletionHandler:nil];
    } @catch (NSException *ex) {
        (void)ex;
    }
}

- (void)userNotificationCenter:(UNUserNotificationCenter *)center
       willPresentNotification:(UNNotification *)notification
         withCompletionHandler:(void (^)(UNNotificationPresentationOptions))completionHandler {
    (void)center;
    (void)notification;
    if (@available(macOS 11.0, *)) {
        completionHandler(UNNotificationPresentationOptionBanner | UNNotificationPresentationOptionSound);
    } else {
        completionHandler(UNNotificationPresentationOptionSound);
    }
}

- (void)userNotificationCenter:(UNUserNotificationCenter *)center
didReceiveNotificationResponse:(UNNotificationResponse *)response
         withCompletionHandler:(void (^)(void))completionHandler {
    (void)center;
    NSString *route = response.notification.request.content.userInfo[@"route"];
    dispatch_async(dispatch_get_main_queue(), ^{
        [self.window makeKeyAndOrderFront:nil];
        [NSApp activateIgnoringOtherApps:YES];
        if ([self isSafeRelativeRoute:route]) {
            NSString *full = [NSString stringWithFormat:@"%@%@", self.baseOrigin, route];
            NSURL *targetURL = [NSURL URLWithString:full];
            if ([self isAllowedPinnedURL:targetURL]) {
                [self.webView loadRequest:[NSURLRequest requestWithURL:targetURL]];
            }
        }
        completionHandler();
    });
}

- (void)userContentController:(WKUserContentController *)userContentController
      didReceiveScriptMessage:(WKScriptMessage *)message {
    (void)userContentController;
    if ([message.name isEqualToString:@"sdLog"]) {
        NSString *msg = [NSString stringWithFormat:@"%@", message.body];
        [self.jsErrors addObject:msg];
        return;
    }
    if ([message.name isEqualToString:@"sdNotify"]) {
        if (!message.frameInfo.isMainFrame ||
            ![self isAllowedPinnedURL:message.frameInfo.request.URL]) {
            return;
        }
        if (![message.body isKindOfClass:[NSDictionary class]]) return;
        NSDictionary *dict = (NSDictionary *)message.body;
        NSString *title = [dict[@"title"] isKindOfClass:[NSString class]] ? dict[@"title"] : @"";
        NSString *body = [dict[@"body"] isKindOfClass:[NSString class]] ? dict[@"body"] : @"";
        NSString *route = [dict[@"route"] isKindOfClass:[NSString class]] ? dict[@"route"] : @"/";
        if (title.length == 0) return;
        if (![self isSafeRelativeRoute:route]) route = @"/";
        [self postLocalNotificationTitle:title body:body route:route];
        return;
    }
    if ([message.name isEqualToString:@"sdRestart"]) {
        if (!message.frameInfo.isMainFrame ||
            ![self isAllowedPinnedURL:message.frameInfo.request.URL]) {
            return;
        }
        if (self.captureDir.length > 0 && self.shots.count > 0) return;
        if (self.onRestartCallback == NULL || self.restarting) return;
        self.restarting = YES;
        int (*restartFn)(char *, size_t, char *, size_t, int *) = self.onRestartCallback;
        dispatch_async(dispatch_get_global_queue(DISPATCH_QUEUE_PRIORITY_DEFAULT, 0), ^{
            char originBuf[256];
            char urlBuf[1024];
            int newPort = 0;
            memset(originBuf, 0, sizeof(originBuf));
            memset(urlBuf, 0, sizeof(urlBuf));
            int rc = restartFn(originBuf, sizeof(originBuf), urlBuf, sizeof(urlBuf), &newPort);
            NSString *nextOrigin =
                rc == 1 ? [NSString stringWithUTF8String:originBuf] : nil;
            NSString *nextURL =
                rc == 1 ? [NSString stringWithUTF8String:urlBuf] : nil;
            dispatch_async(dispatch_get_main_queue(), ^{
                self.restarting = NO;
                if (rc == 1 && nextOrigin.length > 0 && nextURL.length > 0 && newPort > 0) {
                    self.baseOrigin = nextOrigin;
                    self.startURL = nextURL;
                    self.pinnedPort = newPort;
                    NSURL *u = [NSURL URLWithString:nextURL];
                    if (u != nil && [self isAllowedPinnedURL:u]) {
                        [self.webView loadRequest:[NSURLRequest requestWithURL:u]];
                        return;
                    }
                }
                [self.webView
                    evaluateJavaScript:
                        @"try { if (typeof window.__sdRestartFailed === 'function') window.__sdRestartFailed('Failed to restart managed Sourdough daemon.'); } catch(_) {}"
                     completionHandler:nil];
            });
        });
        return;
    }
}

- (void)observeValueForKeyPath:(NSString *)keyPath
                      ofObject:(id)object
                        change:(NSDictionary<NSKeyValueChangeKey, id> *)change
                       context:(void *)context {
    (void)change;
    (void)context;
    if (object == self.webView && [keyPath isEqualToString:@"title"]) {
        NSString *newTitle = self.webView.title;
        if (newTitle.length > 0) {
            [self.window setTitle:newTitle];
        }
    }
}

- (void)webView:(WKWebView *)webView
decidePolicyForNavigationAction:(WKNavigationAction *)navigationAction
decisionHandler:(void (^)(WKNavigationActionPolicy))decisionHandler {
    (void)webView;
    NSURL *reqURL = navigationAction.request.URL;
    if ([self isAllowedPinnedURL:reqURL]) {
        decisionHandler(WKNavigationActionPolicyAllow);
    } else {
        decisionHandler(WKNavigationActionPolicyCancel);
    }
}

- (WKWebView *)webView:(WKWebView *)webView
createWebViewWithConfiguration:(WKWebViewConfiguration *)configuration
           forNavigationAction:(WKNavigationAction *)navigationAction
                windowFeatures:(WKWindowFeatures *)windowFeatures {
    (void)configuration;
    (void)windowFeatures;
    NSURL *reqURL = navigationAction.request.URL;
    if ([self isAllowedPinnedURL:reqURL]) {
        [webView loadRequest:navigationAction.request];
    }
    return nil;
}

- (void)applicationDidFinishLaunching:(NSNotification *)notification {
    (void)notification;
    self.jsErrors = [NSMutableArray array];
    NSImage *appIcon = [self buildSourdoughAppIcon];
    if (appIcon != nil) {
        [NSApp setApplicationIconImage:appIcon];
    }
    [self setupMainMenu];

    WKWebViewConfiguration *config = [[WKWebViewConfiguration alloc] init];
    config.websiteDataStore = [WKWebsiteDataStore nonPersistentDataStore];

    NSString *bootJS = [NSString stringWithFormat:
        @"try { document.documentElement.dataset.desktopHost = 'macos'; } catch(_) {}"
         "window.__sdManagedRestartSupported = %s;"
         "window.__sdErrors = [];"
         "window.addEventListener('error', function(e){"
         "  window.__sdErrors.push('error: ' + (e.message || e.error));"
         "  try { window.webkit.messageHandlers.sdLog.postMessage('error: ' + (e.message || e.error)); } catch(_){}"
         "});"
         "window.addEventListener('unhandledrejection', function(e){"
         "  window.__sdErrors.push('rejection: ' + String(e.reason));"
         "  try { window.webkit.messageHandlers.sdLog.postMessage('rejection: ' + String(e.reason)); } catch(_){}"
         "});"
         "var _origErr = console.error;"
         "console.error = function(){"
         "  var s = Array.prototype.slice.call(arguments).map(String).join(' ');"
         "  window.__sdErrors.push('console.error: ' + s);"
         "  try { window.webkit.messageHandlers.sdLog.postMessage('console.error: ' + s); } catch(_){}"
         "  return _origErr.apply(console, arguments);"
         "};",
        self.onRestartCallback != NULL ? "true" : "false"];

    WKUserScript *script =
        [[WKUserScript alloc] initWithSource:bootJS
                               injectionTime:WKUserScriptInjectionTimeAtDocumentStart
                            forMainFrameOnly:YES];
    [config.userContentController addUserScript:script];
    [config.userContentController addScriptMessageHandler:self name:@"sdLog"];
    [config.userContentController addScriptMessageHandler:self name:@"sdNotify"];
    [config.userContentController addScriptMessageHandler:self name:@"sdRestart"];

    NSRect frame = NSMakeRect(80, 80, self.defaultWidth, self.defaultHeight);
    NSWindowStyleMask style =
        NSWindowStyleMaskTitled |
        NSWindowStyleMaskClosable |
        NSWindowStyleMaskMiniaturizable |
        NSWindowStyleMaskResizable |
        NSWindowStyleMaskFullSizeContentView;
    self.window = [[NSWindow alloc] initWithContentRect:frame
                                              styleMask:style
                                                backing:NSBackingStoreBuffered
                                                  defer:NO];
    self.window.titlebarAppearsTransparent = YES;
    self.window.titleVisibility = NSWindowTitleHidden;
    [self.window setMinSize:NSMakeSize(960, 640)];
    [self.window setTitle:@"Sourdough Board"];

    self.webView = [[WKWebView alloc] initWithFrame:NSMakeRect(0, 0, self.defaultWidth, self.defaultHeight)
                                      configuration:config];
    self.webView.navigationDelegate = self;
    self.webView.UIDelegate = self;
    self.webView.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
    [self.window setContentView:self.webView];

    [self.webView addObserver:self
                   forKeyPath:@"title"
                      options:NSKeyValueObservingOptionNew
                      context:nil];
    self.observingTitle = YES;

    [[NSDistributedNotificationCenter defaultCenter]
        addObserver:self
           selector:@selector(handleHostLockNotification:)
               name:@"com.apple.screenIsLocked"
             object:nil];
    [[[NSWorkspace sharedWorkspace] notificationCenter]
        addObserver:self
           selector:@selector(handleHostLockNotification:)
               name:NSWorkspaceWillSleepNotification
             object:nil];

    [self setupNativeNotificationsIfBundled];

    // Route SIGINT / SIGTERM through NSApp terminate so applicationWillTerminate:
    // cleanly stops any managed `sourdough run-company` child process.
    signal(SIGINT, SIG_IGN);
    signal(SIGTERM, SIG_IGN);
    self.sigintSource = dispatch_source_create(
        DISPATCH_SOURCE_TYPE_SIGNAL, SIGINT, 0, dispatch_get_main_queue());
    dispatch_source_set_event_handler(self.sigintSource, ^{
        [NSApp terminate:nil];
    });
    dispatch_resume(self.sigintSource);

    self.sigtermSource = dispatch_source_create(
        DISPATCH_SOURCE_TYPE_SIGNAL, SIGTERM, 0, dispatch_get_main_queue());
    dispatch_source_set_event_handler(self.sigtermSource, ^{
        [NSApp terminate:nil];
    });
    dispatch_resume(self.sigtermSource);

    if (self.captureDir.length > 0 && self.shots.count > 0) {
        NSError *dirErr = nil;
        BOOL dirOK = [[NSFileManager defaultManager]
            createDirectoryAtPath:self.captureDir
      withIntermediateDirectories:YES
                       attributes:nil
                            error:&dirErr];
        if (!dirOK) {
            fprintf(stderr, "CAPTURE_DIR_ERR(%s): %s\n",
                    [self.captureDir UTF8String],
                    dirErr ? [[dirErr localizedDescription] UTF8String] : "unable to create directory");
            [self cleanupBeforeExit];
            fflush(stdout);
            fflush(stderr);
            exit(1);
        }
        [self.window orderBack:nil];
        self.shotIndex = 0;
        self.capturedCount = 0;
        self.failedCount = 0;
        [self startCurrentShot];
    } else {
        [self.window center];
        [self.window makeKeyAndOrderFront:nil];
        [NSApp activateIgnoringOtherApps:YES];
        NSURL *u = [NSURL URLWithString:self.startURL];
        if ([self isAllowedPinnedURL:u]) {
            [self.webView loadRequest:[NSURLRequest requestWithURL:u]];
        }
    }
}

- (void)applyShotViewport:(NSDictionary *)shot {
    double w = [shot[@"width"] doubleValue];
    double h = [shot[@"height"] doubleValue];
    if (w <= 0) w = self.defaultWidth;
    if (h <= 0) h = self.defaultHeight;
    [self.window setContentSize:NSMakeSize(w, h)];
    [self.webView setFrame:NSMakeRect(0, 0, w, h)];
}

- (void)startCurrentShot {
    if (self.shotIndex >= (NSInteger)self.shots.count) {
        const char *status = (self.failedCount == 0) ? "ok" : "error";
        fprintf(stdout, "{\"status\":\"%s\",\"captured\":%ld,\"failed\":%ld,\"js_errors\":%lu}\n",
                status,
                (long)self.capturedCount,
                (long)self.failedCount,
                (unsigned long)self.jsErrors.count);
        for (NSString *err in self.jsErrors) {
            fprintf(stderr, "JS_ERR: %s\n", [err UTF8String]);
        }
        fflush(stdout);
        fflush(stderr);
        if (self.failedCount > 0) {
            [self cleanupBeforeExit];
            exit(1);
        }
        [NSApp terminate:nil];
        return;
    }

    NSDictionary *shot = self.shots[self.shotIndex];
    NSString *route = shot[@"route"];
    NSString *theme = shot[@"theme"];
    self.pollCount = 0;
    [self applyShotViewport:shot];

    // Strip optional `#lock` capture trigger from URL path before navigation.
    NSString *navRoute = route;
    if ([navRoute hasSuffix:@"#lock"]) {
        navRoute = [navRoute substringToIndex:navRoute.length - 5];
        if (navRoute.length == 0) navRoute = @"/";
    }

    if (self.shotIndex == 0) {
        NSString *full = [NSString stringWithFormat:@"%@%@", self.baseOrigin, navRoute];
        NSURL *u = [NSURL URLWithString:full];
        [self.webView loadRequest:[NSURLRequest requestWithURL:u]];
    } else {
        NSString *targetFull = [NSString stringWithFormat:@"%@%@", self.baseOrigin, navRoute];
        NSString *navJS = [NSString stringWithFormat:
            @"(function(){"
             "try { localStorage.setItem('sd-yogurt-appearance', '%@'); } catch(_) {}"
             "var go = function(){"
             "  if (window.location.href === '%@') { window.location.reload(); }"
             "  else { window.location.href = '%@'; }"
             "};"
             "fetch('/api/local/preferences', {"
             "  method: 'PUT', credentials: 'same-origin', cache: 'no-store',"
             "  headers: { 'Content-Type': 'application/json' },"
             "  body: JSON.stringify({ appearance: '%@' })"
             "}).then(go, go);"
             "})();",
            theme, targetFull, targetFull, theme];
        [self.webView evaluateJavaScript:navJS completionHandler:nil];
    }
}

- (void)webView:(WKWebView *)webView didFinishNavigation:(WKNavigation *)navigation {
    (void)webView;
    (void)navigation;
    if (self.captureDir.length == 0 || self.shots.count == 0) return;
    if (self.shotIndex >= (NSInteger)self.shots.count) return;

    NSDictionary *shot = self.shots[self.shotIndex];
    NSString *theme = shot[@"theme"];
    NSString *syncThemeJS = [NSString stringWithFormat:
        @"(function(){"
         "var cur = null;"
         "try { cur = localStorage.getItem('sd-yogurt-appearance'); } catch(_) {}"
         "if (cur !== '%@') {"
         "  try { localStorage.setItem('sd-yogurt-appearance', '%@'); } catch(_) {}"
         "  fetch('/api/local/preferences', {"
         "    method: 'PUT', credentials: 'same-origin', cache: 'no-store',"
         "    headers: { 'Content-Type': 'application/json' },"
         "    body: JSON.stringify({ appearance: '%@' })"
         "  }).then(function(){ window.location.reload(); }, function(){ window.location.reload(); });"
         "  return 'reloading';"
         "}"
         "return 'ok';"
         "})();",
        theme, theme, theme];
    [self.webView evaluateJavaScript:syncThemeJS completionHandler:^(id res, NSError *err) {
        (void)err;
        if ([res isKindOfClass:[NSString class]] && [res isEqualToString:@"reloading"]) {
            return;
        }
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(700 * NSEC_PER_MSEC)),
                       dispatch_get_main_queue(), ^{
            [self pollUntilReady];
        });
    }];
}

- (void)pollUntilReady {
    self.pollCount += 1;
    NSString *checkJS =
        @"(function(){"
         "var text = (document.body && document.body.innerText) ? document.body.innerText : '';"
         "var connecting = text.indexOf('Connecting to local control plane') >= 0;"
         "var loadingView = text.indexOf('Loading view') >= 0;"
         "var skeletons = document.querySelectorAll('[aria-busy=\"true\"], .yg-skeleton').length;"
         "return JSON.stringify({connecting: connecting, loadingView: loadingView, skeletons: skeletons, len: text.length});"
         "})();";
    [self.webView evaluateJavaScript:checkJS completionHandler:^(id result, NSError *error) {
        (void)error;
        BOOL ready = NO;
        if ([result isKindOfClass:[NSString class]]) {
            NSData *data = [(NSString *)result dataUsingEncoding:NSUTF8StringEncoding];
            NSDictionary *obj = [NSJSONSerialization JSONObjectWithData:data options:0 error:nil];
            BOOL connecting = [obj[@"connecting"] boolValue];
            BOOL loadingView = [obj[@"loadingView"] boolValue];
            NSInteger skeletons = [obj[@"skeletons"] integerValue];
            NSInteger len = [obj[@"len"] integerValue];
            if (!connecting && !loadingView && skeletons == 0 && len > 40) {
                ready = YES;
            }
        }
        if (ready || self.pollCount >= 24) {
            NSDictionary *shot = self.shots[self.shotIndex];
            NSString *route = shot[@"route"];
            if ([route hasSuffix:@"#lock"]) {
                [self.webView evaluateJavaScript:
                    @"if (typeof window.__sdLockScreen === 'function') { window.__sdLockScreen(); }"
                               completionHandler:nil];
            }
            dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(450 * NSEC_PER_MSEC)),
                           dispatch_get_main_queue(), ^{
                [self captureCurrentShot];
            });
        } else {
            dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(250 * NSEC_PER_MSEC)),
                           dispatch_get_main_queue(), ^{
                [self pollUntilReady];
            });
        }
    }];
}

- (void)captureCurrentShot {
    NSDictionary *shot = self.shots[self.shotIndex];
    NSString *filename = shot[@"file"];
    NSString *route = shot[@"route"];
    NSString *theme = shot[@"theme"];
    double shotW = [shot[@"width"] doubleValue];
    if (shotW <= 0) shotW = self.defaultWidth;
    NSString *outPath = [self.captureDir stringByAppendingPathComponent:filename];

    WKSnapshotConfiguration *snapCfg = [[WKSnapshotConfiguration alloc] init];
    snapCfg.rect = self.webView.bounds;
    snapCfg.snapshotWidth = @(shotW);

    [self.webView takeSnapshotWithConfiguration:snapCfg completionHandler:^(NSImage *image, NSError *error) {
        if (error != nil || image == nil) {
            self.failedCount += 1;
            fprintf(stderr, "SNAP_ERR(%s): %s\n", [filename UTF8String],
                    error ? [[error localizedDescription] UTF8String] : "nil image");
        } else {
            CGImageRef cgImg = [image CGImageForProposedRect:NULL context:nil hints:nil];
            NSBitmapImageRep *rep = cgImg ? [[NSBitmapImageRep alloc] initWithCGImage:cgImg] : nil;
            NSData *png = rep ? [rep representationUsingType:NSBitmapImageFileTypePNG properties:@{}] : nil;
            if (png == nil) {
                self.failedCount += 1;
                fprintf(stderr, "SNAP_ERR(%s): failed to encode PNG\n", [filename UTF8String]);
            } else {
                NSError *writeErr = nil;
                BOOL wrote = [png writeToFile:outPath
                                      options:NSDataWritingAtomic
                                        error:&writeErr];
                if (!wrote) {
                    self.failedCount += 1;
                    fprintf(stderr, "WRITE_ERR(%s): %s\n", [outPath UTF8String],
                            writeErr ? [[writeErr localizedDescription] UTF8String] : "write failed");
                } else {
                    self.capturedCount += 1;
                    fprintf(stdout, "CAPTURED %s (%s, %s, %.0fx%.0f) -> %s\n",
                            [filename UTF8String], [route UTF8String], [theme UTF8String],
                            self.webView.bounds.size.width, self.webView.bounds.size.height,
                            [outPath UTF8String]);
                    fflush(stdout);
                }
            }
        }
        self.shotIndex += 1;
        [self startCurrentShot];
    }];
}

- (void)cleanupBeforeExit {
    if (self.observingTitle && self.webView != nil) {
        [self.webView removeObserver:self forKeyPath:@"title"];
        self.observingTitle = NO;
    }
    [[NSDistributedNotificationCenter defaultCenter] removeObserver:self];
    [[[NSWorkspace sharedWorkspace] notificationCenter] removeObserver:self];
    if (self.onTerminateCallback != NULL) {
        void (*cb)(void) = self.onTerminateCallback;
        self.onTerminateCallback = NULL;
        cb();
    }
}

- (void)applicationWillTerminate:(NSNotification *)notification {
    (void)notification;
    [self cleanupBeforeExit];
}

- (BOOL)applicationShouldTerminateAfterLastWindowClosed:(NSApplication *)sender {
    (void)sender;
    return YES;
}

@end

int sd_zig_run_webview(
    const char *base_origin,
    const char *start_url,
    int pinned_port,
    const char *capture_dir,
    const char *shots_spec,
    double width,
    double height,
    void (*on_terminate)(void),
    int (*on_restart)(char *, size_t, char *, size_t, int *)
) {
    @autoreleasepool {
        [NSApplication sharedApplication];
        [NSApp setActivationPolicy:(capture_dir && capture_dir[0] != '\0')
                                       ? NSApplicationActivationPolicyAccessory
                                       : NSApplicationActivationPolicyRegular];

        SourdoughDesktopDelegate *delegate = [[SourdoughDesktopDelegate alloc] init];
        delegate.baseOrigin = [NSString stringWithUTF8String:base_origin];
        delegate.startURL = [NSString stringWithUTF8String:start_url];
        delegate.pinnedPort = pinned_port;
        delegate.captureDir = capture_dir ? [NSString stringWithUTF8String:capture_dir] : @"";
        delegate.defaultWidth = width;
        delegate.defaultHeight = height;
        delegate.onTerminateCallback = on_terminate;
        delegate.onRestartCallback = on_restart;

        NSMutableArray<NSDictionary *> *parsed = [NSMutableArray array];
        if (shots_spec && shots_spec[0] != '\0') {
            NSString *spec = [NSString stringWithUTF8String:shots_spec];
            for (NSString *entry in [spec componentsSeparatedByString:@";"]) {
                if (entry.length == 0) continue;
                NSArray<NSString *> *parts = [entry componentsSeparatedByString:@"|"];
                if (parts.count == 3) {
                    [parsed addObject:@{
                        @"file": parts[0],
                        @"route": parts[1],
                        @"theme": parts[2],
                        @"width": @(width),
                        @"height": @(height),
                    }];
                } else if (parts.count == 5) {
                    [parsed addObject:@{
                        @"file": parts[0],
                        @"route": parts[1],
                        @"theme": parts[2],
                        @"width": @([parts[3] doubleValue]),
                        @"height": @([parts[4] doubleValue]),
                    }];
                }
            }
        }
        delegate.shots = parsed;

        [NSApp setDelegate:delegate];
        [NSApp run];
    }
    return 0;
}
