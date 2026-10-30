#include <hpu/progress.h>
#include <hpu/log.h>
#include <limits.h>
#include <stdint.h>

#ifdef HPU_PROGRESS_HOST_TEST
/* 仅主机单元测试提供这些 hook，不执行 RISC-V CSR 指令。 */
extern const char *progress_host_mainargs(void);
extern void progress_host_enable_cycle(void);
extern uint64_t progress_host_cycle(void);
#else
extern const char __am_mainargs;
#endif

static HPU_TLS unsigned total_subcases;
static HPU_TLS unsigned selected_subcase;
static HPU_TLS int selected_all;
static HPU_TLS int started;
#if HPU_LOG_LEVEL == 2
static HPU_TLS uint64_t previous_cycle;
static HPU_TLS const char *previous_phase;
#endif

static const char *mainargs(void) {
#ifdef HPU_PROGRESS_HOST_TEST
    return progress_host_mainargs();
#else
    return &__am_mainargs;
#endif
}

#if HPU_LOG_LEVEL == 2
static void enable_cycle(void) {
#ifdef HPU_PROGRESS_HOST_TEST
    progress_host_enable_cycle();
#else
    /* main 从 M 模式进入；此处只置 CY，保留其余 mcounteren 位不变。 */
    __asm__ volatile("csrs mcounteren, %0" : : "r"((uintptr_t)1U) : "memory");
#endif
}

static uint64_t read_cycle(void) {
#ifdef HPU_PROGRESS_HOST_TEST
    return progress_host_cycle();
#else
    uint64_t cycle;
    /* M/S 两种模式使用同一个 cycle CSR，不读取计时器，也不使能中断。 */
    __asm__ volatile("rdcycle %0" : "=r"(cycle) : : "memory");
    return cycle;
#endif
}
#endif

static int parse_selection(const char *argument, unsigned count) {
    static const char prefix[] = "subcase=";
    unsigned value = 0U;
    unsigned position = 0U;

    if (argument == NULL || count == 0U) return 1;
    if (argument[0] == '\0' || strcmp(argument, "all") == 0) {
        selected_all = 1;
        selected_subcase = 0U;
        return 0;
    }
    while (prefix[position] != '\0') {
        if (argument[position] != prefix[position]) return 1;
        ++position;
    }
    if (argument[position] == '\0') return 1;
    for (; argument[position] != '\0'; ++position) {
        const char digit = argument[position];
        if (digit < '0' || digit > '9') return 1;
        if (value > (UINT_MAX - (unsigned)(digit - '0')) / 10U) return 1;
        value = value * 10U + (unsigned)(digit - '0');
    }
    if (value >= count) return 1;
    selected_all = 0;
    selected_subcase = value;
    return 0;
}

int progress_begin(const char *case_id, unsigned subcases) {
    const char *argument = mainargs();

    /* 防止后续已进入 S 模式时重复写 M CSR。初始化只允许调用一次。 */
    if (started) {
        LOG_ERROR("[HPU][PROGRESS][FAIL] reason=already-started\n");
        return 1;
    }
    if (case_id == NULL || case_id[0] == '\0' ||
        parse_selection(argument, subcases) != 0) {
        LOG_ERROR("[HPU][PROGRESS][FAIL] reason=invalid-mainargs args=%s "
               "subcases=%u expected=all-or-subcase=N valid_N=0..count-1\n",
               argument != NULL ? argument : "(null)", subcases);
        return 1;
    }
    total_subcases = subcases;
#if HPU_LOG_LEVEL > 0
    if (!selected_all) {
        const char *name = case_id;
        for (const char *cursor = case_id; *cursor != '\0'; ++cursor) {
            if (*cursor == '/') name = cursor + 1;
        }
        if (name[0] == '0' && name[1] == '3' && name[2] == '_' &&
            name[3] >= '0' && name[3] <= '9' &&
            name[4] >= '0' && name[4] <= '9') {
            unsigned length = 5U;
            if (name[length] >= '0' && name[length] <= '9') ++length;
            if (name[length] == '_') {
                char number[7];
                for (unsigned index = 0U; index < length; ++index) number[index] = name[index];
                number[length] = '\0';
                /* 两位历史号和三位新编号均只记录一次，不改变选择和计时。 */
                LOG_EVENT("[HPU][SUBTEST] id=%s_%02u subcase=%u\n",
                          number, selected_subcase + 1U, selected_subcase);
            }
        }
    }
#endif
#if HPU_LOG_LEVEL == 2
    enable_cycle();
    if (selected_all) {
        LOG_DEBUG("[HPU][PROGRESS] case=%s selection=all subcases=%u coverage=full\n",
               case_id, subcases);
    } else {
        LOG_DEBUG("[HPU][PROGRESS] case=%s selection=subcase=%u subcases=%u "
               "coverage=selected-subset-not-full\n",
               case_id, selected_subcase, subcases);
    }
    LOG_DEBUG("[HPU][PROGRESS] timing=CPU-phase-cycles not=HPU-pure-compute "
           "phase-log-print-excluded=1 other-UART-inside-phase-included=1\n");
    previous_phase = "begin";
    previous_cycle = read_cycle();
#endif
    started = 1;
    return 0;
}

int subcase_selected(unsigned index) {
    return started && index < total_subcases &&
        (selected_all || index == selected_subcase);
}

void phase_mark(const char *phase) {
    if (!started || phase == NULL || phase[0] == '\0') {
        LOG_ERROR("[HPU][PHASE][FAIL] reason=invalid-phase-or-not-started\n");
        return;
    }
#if HPU_LOG_LEVEL == 2
    const uint64_t now = read_cycle();
    LOG_DEBUG("[HPU][PHASE] current=%s cycle=%lu previous=%s cpu_elapsed=%lu\n",
           phase, (unsigned long)now, previous_phase,
           (unsigned long)(now - previous_cycle));
    previous_phase = phase;
    /* 不把本条 phase 日志的 UART 阻塞时间归入下一计算阶段。 */
    previous_cycle = read_cycle();
#endif
}
