// Headless WebKit delegate regression test. Never open a real sheet or send an edit.
#import "../desktop/src/confirm.m"
#include <assert.h>

@interface Stub : NSObject
@property NSInteger port;
@property BOOL isMainFrame;
@property(copy) NSString *host, *protocol;
@property(strong) id window, attachedSheet;
@property(weak) id UIDelegate;
@end
@implementation Stub
- (id)securityOrigin { return self; }
- (BOOL)forwarded { return YES; }
@end

@interface TestConfirm : DDNConfirm
@property NSUInteger count;
@property BOOL choice;
@end
@implementation TestConfirm
- (void)present:(NSString *)message window:(NSWindow *)window completion:(void (^)(BOOL))finish {
    self.count++;
    finish(self.choice);
}
@end

int main(void) {
    @autoreleasepool {
        Stub *view = [Stub new], *origin = [Stub new], *original = [Stub new];
        view.UIDelegate = original;
        ddn_enable_confirm((__bridge void *)view, 12345);
        assert([view.UIDelegate respondsToSelector:@selector(forwarded)] && [view.UIDelegate forwarded]);
        TestConfirm *ui = [TestConfirm new];
        ui.port = 12345;
        origin.host = @"127.0.0.1";
        origin.protocol = @"http";
        origin.port = ui.port;
        origin.isMainFrame = YES;
        BOOL (^ask)(void) = ^BOOL{
            __block NSInteger calls = 0;
            __block BOOL accepted = NO;
            [ui webView:(id)view runJavaScriptConfirmPanelWithMessage:@"Discard?"
               initiatedByFrame:(id)origin completionHandler:^(BOOL ok) { calls++; accepted = ok; }];
            assert(calls == 1);
            return accepted;
        };
        ui.choice = YES;
        assert(!ask());
        view.window = [Stub new];
        origin.isMainFrame = NO; assert(!ask());
        origin.isMainFrame = YES;
        origin.port++; assert(!ask()); origin.port--;
        origin.host = @"example.org"; assert(!ask()); origin.host = @"127.0.0.1";
        origin.protocol = @"https"; assert(!ask()); origin.protocol = @"http";
        [view.window setAttachedSheet:[Stub new]]; assert(!ask()); [view.window setAttachedSheet:nil];
        assert(ui.count == 0);
        assert(ask());
        ui.choice = NO;
        assert(!ask() && ui.count == 2);
        puts("Native confirm passed: origin, frame, sheet, forwarding, continue, cancel");
    }
}
