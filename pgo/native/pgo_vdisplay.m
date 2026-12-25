// Minimal fixed-identity macOS CGVirtualDisplay helper for PGO.
// Speaks newline-delimited JSON on stdin/stdout; exits cleanly on EOF so macOS
// automatically tears down all owned virtual displays with zero orphans.

#import <CoreGraphics/CoreGraphics.h>
#import <Foundation/Foundation.h>

@interface CGVirtualDisplayDescriptor : NSObject
@property(retain, nonatomic) dispatch_queue_t queue;
@property(retain, nonatomic) NSString *name;
@property(nonatomic) unsigned int maxPixelsWide;
@property(nonatomic) unsigned int maxPixelsHigh;
@property(nonatomic) CGSize sizeInMillimeters;
@property(nonatomic) unsigned int productID;
@property(nonatomic) unsigned int vendorID;
@property(nonatomic) unsigned int serialNum;
@property(nonatomic) CGPoint redPrimary;
@property(nonatomic) CGPoint greenPrimary;
@property(nonatomic) CGPoint bluePrimary;
@property(nonatomic) CGPoint whitePoint;
@property(copy, nonatomic) void (^terminationHandler)(id, id);
@end

@interface CGVirtualDisplayMode : NSObject
@property(readonly, nonatomic) unsigned int width;
@property(readonly, nonatomic) unsigned int height;
@property(readonly, nonatomic) double refreshRate;
- (instancetype)initWithWidth:(unsigned int)width
                       height:(unsigned int)height
                  refreshRate:(double)refreshRate;
@end

@interface CGVirtualDisplaySettings : NSObject
@property(nonatomic) unsigned int hiDPI;
@property(retain, nonatomic) NSArray<CGVirtualDisplayMode *> *modes;
@end

@interface CGVirtualDisplay : NSObject
@property(readonly, nonatomic) CGDirectDisplayID displayID;
- (instancetype)initWithDescriptor:(CGVirtualDisplayDescriptor *)descriptor;
- (BOOL)applySettings:(CGVirtualDisplaySettings *)settings;
@end

extern CFUUIDRef CGDisplayCreateUUIDFromDisplayID(CGDirectDisplayID display);

static NSString *displayUUIDString(CGDirectDisplayID did) {
    CFUUIDRef uuid = CGDisplayCreateUUIDFromDisplayID(did);
    if (!uuid) {
        return @"";
    }
    CFStringRef str = CFUUIDCreateString(kCFAllocatorDefault, uuid);
    CFRelease(uuid);
    if (!str) {
        return @"";
    }
    return (__bridge_transfer NSString *)str;
}

static void writeJSON(NSDictionary *obj) {
    NSError *err = nil;
    NSData *data = [NSJSONSerialization dataWithJSONObject:obj options:0 error:&err];
    if (!data) {
        fprintf(stdout, "{\"ok\":false,\"error\":\"json_encode_failed\"}\n");
        fflush(stdout);
        return;
    }
    fwrite(data.bytes, 1, data.length, stdout);
    fputc('\n', stdout);
    fflush(stdout);
}

int main(void) {
    @autoreleasepool {
        NSMutableDictionary<NSNumber *, CGVirtualDisplay *> *displays = [NSMutableDictionary new];
        NSMutableDictionary<NSNumber *, NSDictionary *> *meta = [NSMutableDictionary new];
        dispatch_queue_t vdispQueue = dispatch_queue_create("pgo.vdisplay.events", DISPATCH_QUEUE_SERIAL);

        Class descCls = NSClassFromString(@"CGVirtualDisplayDescriptor");
        Class modeCls = NSClassFromString(@"CGVirtualDisplayMode");
        Class settingsCls = NSClassFromString(@"CGVirtualDisplaySettings");
        Class vdispCls = NSClassFromString(@"CGVirtualDisplay");

        if (!descCls || !modeCls || !settingsCls || !vdispCls) {
            writeJSON(@{@"ok": @NO, @"error": @"CGVirtualDisplay classes unavailable on this macOS"});
            return 2;
        }

        char *line = NULL;
        size_t cap = 0;
        ssize_t nread = 0;

        while ((nread = getline(&line, &cap, stdin)) != -1) {
            @autoreleasepool {
                NSData *raw = [NSData dataWithBytes:line length:(NSUInteger)nread];
                NSError *parseErr = nil;
                id parsed = [NSJSONSerialization JSONObjectWithData:raw options:0 error:&parseErr];
                if (![parsed isKindOfClass:[NSDictionary class]]) {
                    writeJSON(@{@"ok": @NO, @"error": @"invalid_json"});
                    continue;
                }
                NSDictionary *req = (NSDictionary *)parsed;
                NSString *cmd = [req[@"cmd"] isKindOfClass:[NSString class]] ? req[@"cmd"] : @"";

                if ([cmd isEqualToString:@"ping"]) {
                    writeJSON(@{@"ok": @YES, @"pong": @YES});
                    continue;
                }

                if ([cmd isEqualToString:@"create"]) {
                    NSString *name = [req[@"name"] isKindOfClass:[NSString class]] ? req[@"name"] : @"PGO-Slot";
                    unsigned int width = req[@"width"] ? [req[@"width"] unsignedIntValue] : 1920;
                    unsigned int height = req[@"height"] ? [req[@"height"] unsignedIntValue] : 1080;
                    unsigned int vendorID = req[@"vendor_id"] ? [req[@"vendor_id"] unsignedIntValue] : 0x5047;
                    unsigned int productID = req[@"product_id"] ? [req[@"product_id"] unsignedIntValue] : 1;
                    unsigned int serialNum = req[@"serial_num"] ? [req[@"serial_num"] unsignedIntValue] : 0x50474F01;
                    unsigned int hiDPI = req[@"hi_dpi"] ? [req[@"hi_dpi"] unsignedIntValue] : 0;

                    CGVirtualDisplayDescriptor *desc = [[descCls alloc] init];
                    desc.queue = vdispQueue;
                    desc.name = name;
                    desc.maxPixelsWide = width;
                    desc.maxPixelsHigh = height;
                    desc.sizeInMillimeters = CGSizeMake(527.0, 296.0);
                    desc.vendorID = vendorID;
                    desc.productID = productID;
                    desc.serialNum = serialNum;
                    // Standard sRGB chromaticity primaries for deterministic ColorSync identity
                    desc.redPrimary = CGPointMake(0.6400, 0.3300);
                    desc.greenPrimary = CGPointMake(0.3000, 0.6000);
                    desc.bluePrimary = CGPointMake(0.1500, 0.0600);
                    desc.whitePoint = CGPointMake(0.3127, 0.3290);

                    CGVirtualDisplay *disp = [[vdispCls alloc] initWithDescriptor:desc];
                    if (!disp || disp.displayID == 0) {
                        writeJSON(@{@"ok": @NO, @"error": @"CGVirtualDisplay init failed"});
                        continue;
                    }

                    CGVirtualDisplayMode *mode = [[modeCls alloc] initWithWidth:width height:height refreshRate:60.0];
                    CGVirtualDisplaySettings *settings = [[settingsCls alloc] init];
                    settings.hiDPI = hiDPI;
                    settings.modes = @[mode];
                    BOOL applied = [disp applySettings:settings];
                    if (!applied) {
                        writeJSON(@{@"ok": @NO, @"error": @"CGVirtualDisplay applySettings failed"});
                        continue;
                    }

                    CGDirectDisplayID did = disp.displayID;
                    NSNumber *key = @(did);
                    displays[key] = disp;
                    meta[key] = @{
                        @"name": name,
                        @"vendor_id": @(vendorID),
                        @"product_id": @(productID),
                        @"serial_num": @(serialNum),
                    };

                    // Brief settle so CoreGraphics registers bounds & UUID
                    CGRect bounds = CGDisplayBounds(did);
                    for (int i = 0; i < 10 && (bounds.size.width <= 0 || bounds.size.height <= 0); i++) {
                        usleep(50000);
                        bounds = CGDisplayBounds(did);
                    }
                    NSString *uuid = displayUUIDString(did);

                    writeJSON(@{
                        @"ok": @YES,
                        @"display_id": @(did),
                        @"uuid": uuid,
                        @"name": name,
                        @"x": @(bounds.origin.x),
                        @"y": @(bounds.origin.y),
                        @"width": @(bounds.size.width > 0 ? bounds.size.width : (double)width),
                        @"height": @(bounds.size.height > 0 ? bounds.size.height : (double)height),
                        @"vendor_id": @(vendorID),
                        @"product_id": @(productID),
                        @"serial_num": @(serialNum),
                    });
                    continue;
                }

                if ([cmd isEqualToString:@"remove"]) {
                    if (!req[@"display_id"]) {
                        writeJSON(@{@"ok": @NO, @"error": @"display_id required"});
                        continue;
                    }
                    NSNumber *key = @([req[@"display_id"] unsignedIntValue]);
                    BOOL existed = (displays[key] != nil);
                    [displays removeObjectForKey:key];
                    [meta removeObjectForKey:key];
                    writeJSON(@{
                        @"ok": @YES,
                        @"removed": @(existed),
                        @"display_id": key,
                    });
                    continue;
                }

                if ([cmd isEqualToString:@"list"]) {
                    NSMutableArray *arr = [NSMutableArray new];
                    NSArray<NSNumber *> *sortedKeys = [[displays allKeys] sortedArrayUsingSelector:@selector(compare:)];
                    for (NSNumber *key in sortedKeys) {
                        CGDirectDisplayID did = [key unsignedIntValue];
                        CGRect bounds = CGDisplayBounds(did);
                        NSDictionary *m = meta[key] ?: @{};
                        [arr addObject:@{
                            @"display_id": key,
                            @"uuid": displayUUIDString(did),
                            @"name": m[@"name"] ?: @"",
                            @"x": @(bounds.origin.x),
                            @"y": @(bounds.origin.y),
                            @"width": @(bounds.size.width),
                            @"height": @(bounds.size.height),
                            @"vendor_id": m[@"vendor_id"] ?: @0,
                            @"product_id": m[@"product_id"] ?: @0,
                            @"serial_num": m[@"serial_num"] ?: @0,
                        }];
                    }
                    writeJSON(@{@"ok": @YES, @"displays": arr});
                    continue;
                }

                writeJSON(@{@"ok": @NO, @"error": [NSString stringWithFormat:@"unknown_cmd:%@", cmd]});
            }
        }

        free(line);
        [displays removeAllObjects];
        [meta removeAllObjects];
    }
    return 0;
}
