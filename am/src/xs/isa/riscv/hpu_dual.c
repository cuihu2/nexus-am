/* Two-hart coordination; generated HPU arithmetic programs stay intact. */
#ifdef HPU_DUAL_HOST_TEST
#include <stdio.h>
#include <time.h>
#else
#include <xs.h>
#endif
#include <hpu_dual.h>
#include <stdarg.h>

#ifndef HPU_DUAL_TIMEOUT
#define HPU_DUAL_TIMEOUT UINT64_C(300000000)
#endif
#ifndef HPU_DUAL_POLL_LIMIT
#define HPU_DUAL_POLL_LIMIT UINT32_C(100000000)
#endif

__thread unsigned hpu_dual_hart;
static __thread volatile uint64_t tls_cookie = UINT64_C(0x4850554455414c31);
static __thread uint32_t issue_generation, program_generation, measured_issue;

struct dual_hart_record {
  uint32_t booted, issue_ready, program_done, done;
  int32_t result;
  uint32_t measured_issue;
  uint64_t start, end;
  uint64_t padding[3];
} __attribute__((aligned(64)));
volatile struct dual_hart_record hpu_dual_records[2];
/* The unexpected-machine-trap path publishes this before nonzero termination. */
volatile uint32_t hpu_dual_abort_code;
static uint32_t boot_release, issue_release, program_release, finish_release, log_lock;
volatile uint64_t hpu_dual_pair_start, hpu_dual_pair_end;

#ifdef HPU_DUAL_HOST_TEST
const char __am_mainargs[] __attribute__((weak)) = "unknown";
void __attribute__((weak)) hpu_dual_host_platform_init(void) {}
#else
extern const char __am_mainargs[];
#endif

const char *hpu_dual_case_name(void) {
  return __am_mainargs[0] ? __am_mainargs : "unknown";
}

static uint64_t now(void) {
#ifdef HPU_DUAL_HOST_TEST
  struct timespec ts;
  clock_gettime(CLOCK_MONOTONIC, &ts);
  return (uint64_t)ts.tv_sec * UINT64_C(1000000000) + ts.tv_nsec;
#else
  uint64_t cycle;
  __asm__ volatile("fence rw,rw; rdcycle %0" : "=r"(cycle) : : "memory");
  return cycle;
#endif
}

static uint32_t load(const volatile uint32_t *p) {
  return __atomic_load_n(p, __ATOMIC_ACQUIRE);
}
static void store(volatile uint32_t *p, uint32_t value) {
  __atomic_store_n(p, value, __ATOMIC_RELEASE);
}
static int abort_with(int result) {
  uint32_t empty = 0;
  if (result == 0) result = 2;
  __atomic_compare_exchange_n(&hpu_dual_abort_code, &empty, (uint32_t)result,
                              0, __ATOMIC_RELEASE, __ATOMIC_RELAXED);
  return (int32_t)load(&hpu_dual_abort_code);
}

int hpu_dual_log(const char *format, ...) {
  /* Never print from an ISR. An abandoned logger cannot block fail-stop. */
  uint64_t start = now();
  uint32_t polls = 0;
  while (__atomic_exchange_n(&log_lock, 1U, __ATOMIC_ACQUIRE)) {
    if (++polls >= HPU_DUAL_POLL_LIMIT || now() - start >= HPU_DUAL_TIMEOUT) {
      abort_with(2);
      return -1;
    }
  }
  printf("[DUAL][hart=%u] ", hpu_dual_hart);
  va_list arguments;
  va_start(arguments, format);
  int result = vprintf(format, arguments);
  va_end(arguments);
  store(&log_lock, 0);
  return result;
}

static int wait_for(const volatile uint32_t *p, uint32_t generation,
                    const char *stage, int finishing) {
  const unsigned hart = hpu_dual_hart;
  uint64_t start = now();
  uint32_t polls = 0;
  for (;;) {
    int failure = (int32_t)load(&hpu_dual_abort_code);
    if (failure) return failure;
    if (load(p) >= generation) return (int32_t)load(&hpu_dual_abort_code);
    if (load(&hpu_dual_records[hart ^ 1].done)) {
      int peer = hpu_dual_records[hart ^ 1].result;
      if (peer || !finishing) {
        hpu_dual_log("[FAIL] peer-finished stage=%s peer_rc=%d case=%s\n",
                     stage, peer, hpu_dual_case_name());
        return abort_with(peer);
      }
    }
    if (++polls >= HPU_DUAL_POLL_LIMIT || now() - start >= HPU_DUAL_TIMEOUT) {
      hpu_dual_log("[FAIL] timeout stage=%s generation=%u budget=%lu case=%s\n",
                   stage, generation, (unsigned long)HPU_DUAL_TIMEOUT, hpu_dual_case_name());
      return abort_with(2);
    }
  }
}

void hpu_dual_boot(void) {
  unsigned hart = hpu_dual_hart;
  /* Assembly has already copied .tdata, zeroed .tbss and installed this hart ID. */
  if (hart >= 2 || tls_cookie != UINT64_C(0x4850554455414c31)) {
    abort_with(2);
#ifndef HPU_DUAL_HOST_TEST
    _halt(2);
#endif
    return;
  }
  if (hart == 0) {
#ifdef HPU_DUAL_HOST_TEST
    hpu_dual_host_platform_init();
#else
    extern int g_config_disable_timer;
    extern void __am_init_uartlite(void);
    extern void __am_init_16550(void);
#ifdef UART16550
    __am_init_16550();
#else
    __am_init_uartlite();
#endif
    g_config_disable_timer = 1;
    plic_init(258, 4);
#endif
    store(&boot_release, 1);
  } else if (wait_for(&boot_release, 1, "leader-init", 0)) {
#ifndef HPU_DUAL_HOST_TEST
    _halt(2);
#endif
    return;
  }
#ifndef HPU_DUAL_HOST_TEST
  __asm__ volatile("csrs mcounteren,%0" : : "r"((uintptr_t)1) : "memory");
#endif
  hpu_dual_log("[BOOT] csr=0x%lx irq=%u context=%u ddr_stride=0x%lx case=%s\n",
               0x08000000UL + hart * 0x1000UL, 257U + hart, 1U + 2U * hart,
               (unsigned long)HPU_DUAL_DDR_STRIDE, hpu_dual_case_name());
  store(&hpu_dual_records[hart].booted, 1);
  if (wait_for(&hpu_dual_records[hart ^ 1].booted, 1, "peer-boot", 0)) {
#ifndef HPU_DUAL_HOST_TEST
    _halt(2);
#endif
  }
}

int hpu_dual_issue_barrier(void) {
  const unsigned hart = hpu_dual_hart;
  if (hart >= 2 || issue_generation == UINT32_MAX || load(&hpu_dual_records[hart].done)) return abort_with(2);
  const uint32_t generation = ++issue_generation;
  store(&hpu_dual_records[hart].issue_ready, generation);
  int failure;
  if (hart == 0) {
    failure = wait_for(&hpu_dual_records[1].issue_ready, generation, "peer-issue-ready", 0);
    if (failure) return failure;
    /* Both pair timestamps use hart0's clock, never a cross-hart subtraction. */
    hpu_dual_pair_start = now();
    store(&issue_release, generation);
  } else {
    failure = wait_for(&issue_release, generation, "issue-release", 0);
    if (failure) return failure;
  }
  return (int32_t)load(&hpu_dual_abort_code);
}

int hpu_dual_program_done(uint64_t start, uint64_t end) {
  const unsigned hart = hpu_dual_hart;
  if (hart >= 2 || !issue_generation || issue_generation <= measured_issue ||
      program_generation == UINT32_MAX || end <= start || load(&hpu_dual_records[hart].done)) return abort_with(2);
  const uint32_t generation = ++program_generation;
  measured_issue = issue_generation;
  hpu_dual_records[hart].start = start;
  hpu_dual_records[hart].end = end;
  hpu_dual_records[hart].measured_issue = measured_issue;
  store(&hpu_dual_records[hart].program_done, generation);
  int failure;
  if (hart == 0) {
    failure = wait_for(&hpu_dual_records[1].program_done, generation, "peer-program-done", 0);
    if (failure) return failure;
    if (hpu_dual_records[1].measured_issue != measured_issue) return abort_with(2);
    hpu_dual_pair_end = now();
    store(&program_release, generation);
  } else {
    failure = wait_for(&program_release, generation, "program-release", 0);
    if (failure) return failure;
  }
  return (int32_t)load(&hpu_dual_abort_code);
}

int hpu_dual_finish(int result) {
  const unsigned hart = hpu_dual_hart;
  if (hart >= 2) return abort_with(2);
  hpu_dual_records[hart].result = result;
  store(&hpu_dual_records[hart].done, 1);
  if (result) abort_with(result);
  if (hart != 0) {
    int failure = wait_for(&finish_release, 1, "leader-finish", 1);
    if (failure) return failure;
#ifdef HPU_DUAL_HOST_TEST
    return 0;
#else
    /* Hart1 never emits successful termination. Fail-stop if the leader does
     * not terminate after release; do not spin forever after a failed leader. */
    uint64_t start = now();
    uint32_t polls = 0;
    while (++polls < HPU_DUAL_POLL_LIMIT && now() - start < HPU_DUAL_TIMEOUT) {
      failure = (int32_t)load(&hpu_dual_abort_code);
      if (failure) return failure;
    }
    return abort_with(2);
#endif
  }
  int failure = wait_for(&hpu_dual_records[1].done, 1, "peer-check-done", 1);
  int peer_done = load(&hpu_dual_records[1].done) != 0;
  int peer_result = peer_done ? hpu_dual_records[1].result : 0;
  /* done/result can become visible before the peer's following abort store.
   * Never derive success from the shared abort word alone. */
  if (result || peer_result || !peer_done) failure = abort_with(result ? result : peer_result);
  if (hpu_dual_log("[RESULT] hart0_rc=%d hart1_rc=%d hart1_done=%u case=%s\n",
                   result, peer_result, peer_done, hpu_dual_case_name()) < 0) failure = abort_with(2);
  if (!failure && !result && !peer_result && peer_done &&
      load(&hpu_dual_records[0].program_done) && load(&hpu_dual_records[1].program_done)) {
    for (unsigned i = 0; i < 2; ++i) {
#ifdef HPU_DUAL_HOST_TEST
      if (hpu_dual_log("[HOST-PERF] hart=%u metric=issue_to_irq_done_v1 nanoseconds=%lu clock_source=host_ns hardware_verified=0 verified=0 case=%s\n",
#else
      if (hpu_dual_log("[PERF] hart=%u metric=issue_to_irq_done_v1 cycles=%lu verified=1 case=%s\n",
#endif
           i, (unsigned long)(hpu_dual_records[i].end - hpu_dual_records[i].start), hpu_dual_case_name()) < 0) failure = abort_with(2);
    }
#ifdef HPU_DUAL_HOST_TEST
    if (hpu_dual_log("[HOST-PERF] jobs=2 metric=release_to_both_irq_done_v1 nanoseconds=%lu clock_source=host_ns hardware_verified=0 verified=0 case=%s\n",
#else
    if (hpu_dual_log("[PERF] jobs=2 metric=release_to_both_irq_done_v1 cycles=%lu verified=1 case=%s\n",
#endif
         (unsigned long)(hpu_dual_pair_end - hpu_dual_pair_start), hpu_dual_case_name()) < 0) failure = abort_with(2);
  }
  if (!failure) failure = (int32_t)load(&hpu_dual_abort_code);
  if (hpu_dual_log(failure ? "[FAIL] both_harts_checked=%u case=%s\n" : "[PASS] both_harts_checked=%u case=%s\n",
                   peer_done, hpu_dual_case_name()) < 0) failure = abort_with(2);
  store(&finish_release, 1);
  return failure ? failure : 0;
}
