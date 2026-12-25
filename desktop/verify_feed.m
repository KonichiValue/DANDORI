/* Disposable fixture for verify_public_release.py. No install or update download. */
#import <Foundation/Foundation.h>
#import <Sparkle/Sparkle.h>

@interface FeedProbe : NSObject <SPUUpdaterDelegate>
@property BOOL verified;
@end

@implementation FeedProbe
- (void)updater:(SPUUpdater *)updater didFinishLoadingAppcast:(SUAppcast *)cast {
    self.verified = cast.items.count == 1 &&
        cast.signingValidationStatus == SPUAppcastSigningValidationStatusSucceeded;
}

- (void)updater:(SPUUpdater *)updater didFindValidUpdate:(SUAppcastItem *)item {
    if (!self.verified) exit(2);
    printf("%s\n%s\n%s\n", item.versionString.UTF8String, item.displayVersionString.UTF8String,
           item.fileURL.absoluteString.UTF8String);
    exit(0);
}

- (void)updater:(SPUUpdater *)updater didAbortWithError:(NSError *)error {
    if ([error.domain isEqualToString:SUSparkleErrorDomain] && error.code == SUAppcastParseError) exit(3);
    exit(4);
}
@end

int main(void) {
    @autoreleasepool {
        FeedProbe *probe = [FeedProbe new];
        NSBundle *host = [NSBundle mainBundle];
        SPUUpdater *updater = [[SPUUpdater alloc] initWithHostBundle:host applicationBundle:host
                                                        userDriver:(id)probe delegate:probe];
        if (![updater startUpdater:NULL]) return 5;
        [updater checkForUpdateInformation];
        [[NSRunLoop currentRunLoop] runUntilDate:[NSDate dateWithTimeIntervalSinceNow:8]];
        return 6;
    }
}
