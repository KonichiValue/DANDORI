// Wry leaves JavaScript confirm() unhandled on macOS. WebKit then silently
// returns false. Keep Wry in charge of all other UI, including new windows.
#import <WebKit/WebKit.h>
#import <objc/runtime.h>

@interface DDNConfirm : NSObject <WKUIDelegate>
@property(nonatomic, strong) id<WKUIDelegate> original;
@property(nonatomic) NSInteger port;
@end

@implementation DDNConfirm
- (BOOL)respondsToSelector:(SEL)selector {
    return [super respondsToSelector:selector] || [self.original respondsToSelector:selector];
}
- (id)forwardingTargetForSelector:(SEL)selector {
    return [self.original respondsToSelector:selector] ? self.original : [super forwardingTargetForSelector:selector];
}
- (void)webView:(WKWebView *)view runJavaScriptConfirmPanelWithMessage:(NSString *)message
    initiatedByFrame:(WKFrameInfo *)frame completionHandler:(void (^)(BOOL))finish {
    WKSecurityOrigin *origin = frame.securityOrigin;
    NSWindow *window = view.window;
    if (!window || window.attachedSheet || !frame.isMainFrame ||
        ![origin.protocol isEqualToString:@"http"] || ![origin.host isEqualToString:@"127.0.0.1"] ||
        origin.port != self.port) {
        finish(NO);
        return;
    }
    [self present:message window:window completion:finish];
}
- (void)present:(NSString *)message window:(NSWindow *)window completion:(void (^)(BOOL))finish {
    NSAlert *alert = [NSAlert new];
    alert.messageText = @"DANDORI";
    alert.informativeText = message;
    [alert addButtonWithTitle:@"Continue"].keyEquivalent = @"";
    [alert addButtonWithTitle:@"Cancel"].keyEquivalent = @"\e";
    [alert beginSheetModalForWindow:window completionHandler:^(NSModalResponse result) {
        finish(result == NSAlertFirstButtonReturn);
    }];
}
@end

void ddn_enable_confirm(void *rawView, unsigned short port) {
    WKWebView *view = (__bridge WKWebView *)rawView;
    DDNConfirm *proxy = [DDNConfirm new];
    proxy.original = view.UIDelegate;
    proxy.port = port;
    // WKWebView keeps only a weak reference to its UI delegate.
    static char key;
    objc_setAssociatedObject(view, &key, proxy, OBJC_ASSOCIATION_RETAIN_NONATOMIC);
    view.UIDelegate = proxy;
}
