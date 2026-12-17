/* The vendor-partition subset of libbinder_ndk's binder_stability.h (an LLNDK header
 * the NDK does not ship). The symbols are exported by the device's libbinder_ndk.so. */
#pragma once
#include <android/binder_ibinder.h>
__BEGIN_DECLS
enum { FLAG_PRIVATE_VENDOR = 0x10000000 };
enum { FLAG_PRIVATE_LOCAL = FLAG_PRIVATE_VENDOR };
void AIBinder_markVendorStability(AIBinder* binder);
void AIBinder_markVintfStability(AIBinder* binder);
static inline void AIBinder_markCompilationUnitStability(AIBinder* binder) {
    AIBinder_markVendorStability(binder);
}
__END_DECLS
