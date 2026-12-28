// The signed outer bundle owns the updater. Never install an update into
// the engine helper or allow a WebView to supply a feed, key or callback.
#import <AppKit/AppKit.h>

@protocol DDNUpdater <NSObject>
@property BOOL automaticallyChecksForUpdates;
@property(readonly) BOOL canCheckForUpdates;
@end
@protocol DDNController <NSObject>
- (id)initWithStartingUpdater:(BOOL)start updaterDelegate:(id)delegate userDriverDelegate:(id)driver;
- (id<DDNUpdater>)updater;
- (void)checkForUpdates:(id)sender;
@end

@interface DDNDelegate : NSObject
@property BOOL attached;
@property BOOL upgradeFound;
@property(copy) void (^resume)(void);
@end
typedef void (*Ready)(void);
static Ready requestStop;
static DDNDelegate *delegate;
static id<DDNController> controller;

@implementation DDNDelegate
- (BOOL)updater:(id)updater shouldProceedWithUpdate:(id)item updateCheck:(NSInteger)check error:(NSError **)error {
    if (!self.attached) return YES;
    // A registered service owns its deployment and could still be using
    // another build. An interactive update must not orphan its workspace.
    if (!self.upgradeFound && NSApp.mainWindow) {
        self.upgradeFound = YES;
        NSAlert *alert = [NSAlert new];
        alert.messageText = @"DANDORI has an update";
        alert.informativeText = @"Open Settings → App updates and choose Update and restart. DANDORI checks the signed release and updates your app and background service together.";
        [alert addButtonWithTitle:@"View release"];
        [alert addButtonWithTitle:@"Later"];
        [alert beginSheetModalForWindow:NSApp.mainWindow completionHandler:^(NSModalResponse result) {
            if (result == NSAlertFirstButtonReturn)
                [NSWorkspace.sharedWorkspace openURL:[NSURL URLWithString:@"https://github.com/KonichiValue/DANDORI/releases/latest"]];
        }];
    }
    if (error) *error = [NSError errorWithDomain:@"app.dandori.native" code:1 userInfo:@{
        NSLocalizedDescriptionKey:@"Use the matching release for this background service."
    }];
    return NO;
}
- (BOOL)updater:(id)updater shouldPostponeRelaunchForUpdate:(id)item untilInvokingBlock:(void (^)(void))block {
    self.resume = block;
    // The app remains entirely idle between release checks. Only a pending
    // user-confirmed installation needs to wait for the workspace to drain.
    [NSTimer scheduledTimerWithTimeInterval:3 repeats:YES block:^(NSTimer *timer) {
        if (!self.resume) { [timer invalidate]; return; }
        requestStop();
    }];
    requestStop();
    return YES;
}
@end

int ddn_start(int attached, Ready onReady) {
    requestStop = onReady;
    NSBundle *bundle = NSBundle.mainBundle;
    NSDictionary *info = bundle.infoDictionary;
    if (info[@"DandoriLocalTest"] ||
        ![bundle.bundleIdentifier isEqualToString:@"app.dandori.native"] ||
        ![info[@"SUFeedURL"] isEqualToString:@"https://github.com/KonichiValue/DANDORI/releases/latest/download/dandori-appcast.xml"] ||
        ![info[@"SURequireSignedFeed"] boolValue] ||
        ![info[@"SUVerifyUpdateBeforeExtraction"] boolValue] ||
        ![info[@"SURequireFeedBundleIdentifier"] boolValue] ||
        [info[@"SUAllowsAutomaticUpdates"] boolValue] ||
        ![info[@"SUPublicEDKey"] isKindOfClass:NSString.class] ||
        [[NSData alloc] initWithBase64EncodedString:info[@"SUPublicEDKey"] options:0].length!=32) return 0;
    NSBundle *fw = [NSBundle bundleWithURL:[bundle.privateFrameworksURL URLByAppendingPathComponent:@"Sparkle.framework"]];
    if (![fw load]) return 0;
    Class cls = [fw classNamed:@"SPUStandardUpdaterController"];
    if (!cls) return 0;
    delegate = [DDNDelegate new];
    delegate.attached = (attached != 0);
    controller = [(id<DDNController>)[cls alloc] initWithStartingUpdater:YES updaterDelegate:delegate userDriverDelegate:nil];
    return controller != nil;
}
// Rust invokes these functions exclusively on AppKit's main thread.
int ddn_control(int action) {
    if (!controller) return 0;
    id<DDNUpdater> api = controller.updater;
    if (action == 1 && api.canCheckForUpdates) [controller checkForUpdates:nil];
    if (action == 2 || action == 3) api.automaticallyChecksForUpdates = action == 2;
    return 1 | (api.canCheckForUpdates << 1) | (api.automaticallyChecksForUpdates << 2)
        | ((delegate.resume != nil) << 3) | (delegate.attached << 4) | (delegate.upgradeFound << 5);
}
int ddn_stopped(void) {
    if (!delegate.resume) return 0;
    void (^resume)(void) = delegate.resume;
    delegate.resume = nil;
    resume();
    return 1;
}
