// Compiled into the app bundle before signing. Sparkle owns its native UI,
// signed feed, signature verification, download, install and relaunch lifecycle.
#import <AppKit/AppKit.h>
#import <stdatomic.h>

@protocol DandoriUpdater <NSObject>
@property BOOL automaticallyChecksForUpdates;
@property (readonly) BOOL canCheckForUpdates;
@end
@protocol DandoriController <NSObject>
- (id)initWithStartingUpdater:(BOOL)start updaterDelegate:(id)delegate userDriverDelegate:(id)driver;
- (id<DandoriUpdater>)updater;
- (void)checkForUpdates:(id)sender;
@end

typedef int (*DeskGate)(void);
static DeskGate gate;
static id<DandoriController> controller;
static atomic_int running;
static atomic_int automatic;
static atomic_int delayed;
static atomic_int requested;
static atomic_int stopping;

@interface DandoriDelegate : NSObject <NSApplicationDelegate>
@property(copy) void (^pending)(void);
@property BOOL waitingForTermination;
@end

@implementation DandoriDelegate
- (BOOL)updater:(id)updater shouldPostponeRelaunchForUpdate:(id)item
 untilInvokingBlock:(void (^)(void))resume {
    if (gate()) return NO;
    self.pending = resume;
    delayed = 1;
    return YES;
}
- (NSApplicationTerminateReply)applicationShouldTerminate:(NSApplication *)sender {
    if (gate()) return NSTerminateNow;
    self.waitingForTermination = YES;
    delayed = 1;
    return NSTerminateLater;
}
- (void)tick:(NSTimer *)timer {
    if (stopping) {
        [NSApp stop:nil];
        [NSApp postEvent:[NSEvent otherEventWithType:NSEventTypeApplicationDefined
            location:NSZeroPoint modifierFlags:0 timestamp:0 windowNumber:0 context:nil
            subtype:0 data1:0 data2:0] atStart:NO];
        return;
    }
    if (delayed && gate()) {
        delayed = 0;
        if (self.waitingForTermination) {
            self.waitingForTermination = NO;
            [NSApp replyToApplicationShouldTerminate:YES];
        } else if (self.pending) {
            void (^resume)(void) = self.pending;
            self.pending = nil;
            resume();
        }
    }
    int action = atomic_exchange(&requested, 0);
    id<DandoriUpdater> updater = controller.updater;
    if (action == 1 && updater.canCheckForUpdates) {
        [NSApp activateIgnoringOtherApps:YES];
        [controller checkForUpdates:nil];
    } else if (action == 2 || action == 3) {
        updater.automaticallyChecksForUpdates = (action == 2);
    }
    automatic = updater.automaticallyChecksForUpdates;
    running = updater.canCheckForUpdates ? 1 : 2;
}
@end

int dandoriStatus(void) { return running | (automatic << 2) | (delayed << 3); }
void dandoriAction(int action) { if (action == 4) stopping = 1; else requested = action; }

int dandoriRun(DeskGate canTerminate) {
    @autoreleasepool {
        gate = canTerminate;
        [NSApplication sharedApplication];
        NSURL *url = [NSBundle.mainBundle.privateFrameworksURL URLByAppendingPathComponent:@"Sparkle.framework"];
        NSBundle *bundle = [NSBundle bundleWithURL:url];
        if (![bundle load]) return 1;
        Class cls = [bundle classNamed:@"SPUStandardUpdaterController"];
        if (!cls) return 2;
        DandoriDelegate *delegate = [DandoriDelegate new];
        NSApp.delegate = delegate;
        controller = [(id<DandoriController>)[cls alloc] initWithStartingUpdater:YES updaterDelegate:delegate userDriverDelegate:nil];
        if (!controller) return 3;
        NSTimer *timer = [NSTimer scheduledTimerWithTimeInterval:0.5 target:delegate selector:@selector(tick:) userInfo:nil repeats:YES];
        [NSApp run];
        [timer invalidate];
        return 0;
    }
}
