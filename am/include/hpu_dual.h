#ifndef AM_HPU_DUAL_H
#define AM_HPU_DUAL_H
#include <stdint.h>
#ifdef HPU_DUAL
#define HPU_TLS __thread
#define HPU_DUAL_DDR_STRIDE UINT64_C(0x04000000)
extern __thread unsigned hpu_dual_hart;
static inline uint64_t hpu_dual_mem_base(uint64_t base) {
  return base + (uint64_t)hpu_dual_hart * HPU_DUAL_DDR_STRIDE;
}
void hpu_dual_boot(void);
int hpu_dual_finish(int result);
/* Nonzero: stop issuing, close the local IRQ and return failure. */
int hpu_dual_issue_barrier(void) __attribute__((warn_unused_result));
int hpu_dual_program_done(uint64_t start, uint64_t end) __attribute__((warn_unused_result));
const char *hpu_dual_case_name(void);
int hpu_dual_log(const char *format, ...);
#else
#define HPU_TLS
#endif
#endif
