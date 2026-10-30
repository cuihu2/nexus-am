#ifndef HPU_DUAL_ADAPTER_H
#define HPU_DUAL_ADAPTER_H

/* 普通单核/host测试不依赖AM双核启动头，双核TLS/屏障合同由AM统一提供。 */
#ifdef HPU_DUAL
#include <hpu_dual.h>
#define HPU_DUAL_LANE_FORMAT " lane=%u pair_jobs=2"
#define HPU_DUAL_LANE_ARGUMENT , hpu_dual_hart
#else
#ifndef HPU_TLS
#define HPU_TLS
#endif
#define HPU_DUAL_LANE_FORMAT ""
#define HPU_DUAL_LANE_ARGUMENT
#endif

#endif
