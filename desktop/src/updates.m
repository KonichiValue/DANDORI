// The signed outer bundle owns the updater. Never install an update into
// the engine helper or allow a WebView to supply a feed, key or callback.
#import <AppKit/AppKit.h>

@protocol DDNUpdater <NSObject>
@property BOOL automaticallyChecksForUpdates;
@property(readonly) BOOL canCheckForUpdates;
@property(readonly) BOOL sessionInProgress;
- (void)checkForUpdateInformation;
@end
@protocol DDNController <NSObject>
- (id)initWithStartingUpdater:(BOOL)start updaterDelegate:(id)delegate userDriverDelegate:(id)driver;
- (id<DDNUpdater>)updater;
- (void)checkForUpdates:(id)sender;
@end

@interface DDNDelegate : NSObject
@property BOOL attached;
@property BOOL upgradeFound;
@property BOOL checked;
@property BOOL failed;
@property(copy) void (^resume)(void);
@end
typedef void (*Ready)(void);
static Ready requestStop, offerUpdate;
static DDNDelegate *delegate;
static id<DDNController> controller;

@implementation DDNDelegate
- (void)updater:(id)updater didFindValidUpdate:(id)item {
    if (!self.attached) return;
    if (self.upgradeFound) return;
    self.upgradeFound = YES;
    self.failed = NO;
    dispatch_async(dispatch_get_main_queue(), ^{ offerUpdate(); });
}
- (void)updaterDidNotFindUpdate:(id)updater error:(NSError *)error {
    if (!self.attached) return;
    self.upgradeFound = NO;
    self.failed = NO;
    self.checked = YES;
}
- (void)updater:(id)updater didFinishUpdateCycleForUpdateCheck:(NSInteger)check error:(NSError *)error {
    if (!self.attached) return;
    self.failed = error != nil && !self.checked && !self.upgradeFound;
    dispatch_async(dispatch_get_main_queue(), ^{ offerUpdate(); });
}

- (BOOL)updater:(id)updater shouldProceedWithUpdate:(id)item updateCheck:(NSInteger)check error:(NSError **)error {
    // SPUUpdateCheckUpdateInformation (2) never asks Sparkle to install.
    if (!self.attached || check == 2) return YES;
    // The scheduled check can never replace the outer app independently.
    // Manual checks use Sparkle's UI-free information probe below.
    [self updater:updater didFindValidUpdate:item];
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

int ddn_start(int attached, Ready onReady, Ready onOffer) {
    offerUpdate = onOffer;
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
    if (action == 1 && api.canCheckForUpdates) {
        if (!delegate.attached) [controller checkForUpdates:nil];
        else if (!api.sessionInProgress) {
            delegate.checked = NO;
            delegate.failed = NO;
            [api checkForUpdateInformation];
        }
    }
    if (action == 2 || action == 3) api.automaticallyChecksForUpdates = action == 2;
    BOOL ready = api.canCheckForUpdates && (!delegate.attached || !api.sessionInProgress);
    return 1 | (ready << 1) | (api.automaticallyChecksForUpdates << 2)
        | (delegate.checked << 6) | (delegate.failed << 7)
        | ((delegate.resume != nil) << 3) | (delegate.attached << 4) | (delegate.upgradeFound << 5);
}
int ddn_stopped(void) {
    if (!delegate.resume) return 0;
    void (^resume)(void) = delegate.resume;
    delegate.resume = nil;
    resume();
    return 1;
}
