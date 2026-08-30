#ifdef XTENIA_DEV_HARNESS

#include "XteniaDevHarness.h"

namespace xtenia {

#ifndef XTH_FORK_NAME
#define XTH_FORK_NAME "unknown"
#endif
#ifndef XTH_BUILD_SHA
#define XTH_BUILD_SHA "0000000"
#endif
#ifndef XTH_BUILD_ENV
#define XTH_BUILD_ENV "default"
#endif

const char* DevHarness::kBuildSha = XTH_BUILD_SHA;
const char* DevHarness::kForkName = XTH_FORK_NAME;
const char* DevHarness::kBuildEnv = XTH_BUILD_ENV;

}  // namespace xtenia

#endif
