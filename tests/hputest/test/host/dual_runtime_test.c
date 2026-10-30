/* Coordination/TLS host regression only: no HPU execution or target cycles. */
#include <hpu_dual.h>
#include <pthread.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

struct dual_hart_record {
  uint32_t booted, issue_ready, program_done, done;
  int32_t result;
  uint32_t measured_issue;
  uint64_t start, end;
  uint64_t padding[3];
} __attribute__((aligned(64)));
extern volatile struct dual_hart_record hpu_dual_records[2];
extern volatile uint32_t hpu_dual_abort_code;
extern volatile uint64_t hpu_dual_pair_start, hpu_dual_pair_end;
const char __am_mainargs[] = "dual-host-unit";
static _Atomic unsigned platform_inits, arrived[2], passed[2];
static __thread unsigned sentinel;
static const char *mode;

static void check(int condition, const char *message) {
  if (!condition) { fprintf(stderr, "coordination assertion: %s\n", message); abort(); }
}

void hpu_dual_host_platform_init(void) {
  check(hpu_dual_hart == 0, "only the leader initializes the distributor");
  atomic_fetch_add(&platform_inits, 1);
}

static uint64_t clock_ns(void) {
  struct timespec ts;
  clock_gettime(CLOCK_MONOTONIC, &ts);
  return (uint64_t)ts.tv_sec * UINT64_C(1000000000) + ts.tv_nsec;
}

static void delay(void) {
  const struct timespec ts = { 0, 2000000 };
  nanosleep(&ts, NULL);
}

static void *worker(void *argument) {
  unsigned hart = (unsigned)(uintptr_t)argument;
  hpu_dual_hart = hart;
  sentinel = 0x123400 + hart;
  hpu_dual_boot();
  if (!strcmp(mode, "early-fail") && hart == 1)
    return (void *)(intptr_t)hpu_dual_finish(7);
  if (!strcmp(mode, "early-zero") && hart == 1)
    return (void *)(intptr_t)hpu_dual_finish(0);
  if (!strcmp(mode, "no-issue")) return (void *)(intptr_t)hpu_dual_finish(0);
  unsigned rounds = !strcmp(mode, "success") || !strcmp(mode, "repeat-no-metrics") ? 6 : 1;
  for (unsigned round = 0; round < rounds; ++round) {
    if ((round & 1U) == hart) delay();
    atomic_store_explicit(&arrived[hart], round + 1, memory_order_release);
    int rc = hpu_dual_issue_barrier();
    if (rc) return (void *)(intptr_t)hpu_dual_finish(rc);
    check(atomic_load_explicit(&arrived[hart ^ 1], memory_order_acquire) >= round + 1,
          "a later barrier crossed on an earlier boolean release");
    check(sentinel == 0x123400 + hart, "per-hart TLS was overwritten");
    atomic_fetch_add(&passed[hart], 1);
    if (!strcmp(mode, "repeat-no-metrics")) continue;
    if (!strcmp(mode, "missing-program-done") && hart == 1)
      return (void *)(intptr_t)hpu_dual_finish(0);
    /* Deliberately unrelated local epochs; only each hart's local subtraction
     * may be used. The pair must use the leader's own clock instead. */
    uint64_t offset = (uint64_t)hart * UINT64_C(1000000000000000);
    uint64_t start = clock_ns() + offset;
    delay();
    uint64_t end = clock_ns() + offset;
    rc = hpu_dual_program_done(start, end);
    if (rc) return (void *)(intptr_t)hpu_dual_finish(rc);
    check(hpu_dual_records[hart].start == start && hpu_dual_records[hart].end == end,
          "program timing did not retain the caller's own clock");
  }
  int result = !strcmp(mode, "fail-after-measurement") && hart == 1 ? 9 : 0;
  return (void *)(intptr_t)hpu_dual_finish(result);
}

int main(int argc, char **argv) {
  check(argc == 2, "missing test mode");
  mode = argv[1];
  if (!strcmp(mode, "published-failure-no-abort")) {
    hpu_dual_hart = 0;
    hpu_dual_records[1].result = 7;
    __atomic_store_n(&hpu_dual_records[1].done, 1, __ATOMIC_RELEASE);
    check(hpu_dual_finish(0) != 0, "published peer failure raced into PASS before abort");
    return 0;
  }
  if (!strcmp(mode, "missing-peer")) {
    hpu_dual_hart = 0;
    uint64_t start = clock_ns();
    check(hpu_dual_issue_barrier() != 0, "missing peer falsely released");
    check(clock_ns() - start < UINT64_C(2000000000), "missing-peer wait was not bounded");
    check(hpu_dual_finish(2) != 0, "missing peer falsely passed");
    return 0;
  }
  pthread_t threads[2];
  check(pthread_create(&threads[0], NULL, worker, (void *)(uintptr_t)0) == 0, "thread0 create");
  check(pthread_create(&threads[1], NULL, worker, (void *)(uintptr_t)1) == 0, "thread1 create");
  void *results[2];
  for (unsigned hart = 0; hart < 2; ++hart)
    check(pthread_join(threads[hart], &results[hart]) == 0, "thread join");
  check(atomic_load(&platform_inits) == 1, "platform initialized more than once");
  int success = !strcmp(mode, "success") || !strcmp(mode, "no-issue") || !strcmp(mode, "repeat-no-metrics");
  check(((intptr_t)results[0] == 0) == success && ((intptr_t)results[1] == 0) == success,
        "a peer error became a successful finish");
  if (success) {
    check(!__atomic_load_n(&hpu_dual_abort_code, __ATOMIC_ACQUIRE), "successful run published abort");
    if (strcmp(mode, "no-issue"))
      check(atomic_load(&passed[0]) == 6 && atomic_load(&passed[1]) == 6, "not all generation barriers completed");
    if (!strcmp(mode, "success"))
      check(hpu_dual_pair_end > hpu_dual_pair_start &&
            hpu_dual_pair_end - hpu_dual_pair_start < UINT64_C(1000000000),
            "pair interval used unrelated per-hart clock epochs");
  } else check(__atomic_load_n(&hpu_dual_abort_code, __ATOMIC_ACQUIRE) != 0, "failure not published");
  return 0;
}
