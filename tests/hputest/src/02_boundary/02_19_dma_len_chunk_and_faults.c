#include <hpu/log.h>
#include <hpu/result.h>
#include <hpu/report.h>
#include <hpu/encoding.h>
#include <hpu/it_v2.h>
#include <hpu/completion.h>

/*
 * 评审意见 Q4：DMA 512 行分块阈值（511 / 512 / 513 行）、零长度故障与 DSTORE 越界故障。
 * 布局（基址 MEM_BASE，扩展窗口 1120 行 + 窗外 16 行 guard，共 284 KiB DDR）：
 *   - 源区：  [0, 513)
 *   - 隔离区：[513, 528)
 *   - 目的区：[528, 1041)
 *   - 尾部/窗外 guard：[1041, 1136)
 * 末尾切到 512 行窗口，依次验证 DLOAD len=0 故障与 DSTORE(offset=511, len=2) 越界故障及 W1C 恢复。
 */
#define FAULT_IS_LOAD (1U << 1)
#define FAULT_OBJ_LO3 (7U << 4)

#define DMA_WORD(word_, line_, count_)                                      \
    do {                                                                    \
        register uintptr_t hpu_line_reg __asm__("x10") = (uintptr_t)(line_); \
        register uintptr_t hpu_cnt_reg __asm__("x11") = (uintptr_t)(count_); \
        __asm__ volatile(".word %2"                                         \
                         :                                                  \
                         : "r"(hpu_line_reg), "r"(hpu_cnt_reg),             \
                           "i"((uint32_t)(word_))                           \
                         : "memory");                                       \
    } while (0)

enum {
    SRC_START = 0U,
    DST_START = 528U,
    BIG_WIN_LINES = 1120U,
    TOTAL_LINES = 1136U
};

static int failure(unsigned source_line, const char *phase) {
    const uint32_t status = csr_read(CSR_STATUS);
    const uint32_t fault = csr_read(CSR_FAULT);
    const uint32_t irq = csr_read(CSR_IRQ);
    LOG_ERROR("[HPU][FAIL] phase=%s source_line=%u status=0x%x fault=0x%x irq=0x%x\n",
              phase, source_line, status, fault, irq);
    return case_fail(__FILE__, source_line);
}

static uint32_t data_word(unsigned line, unsigned word) {
    uint32_t v = (line * UINT32_C(0x9e3779b1)) ^ (word * UINT32_C(0x85ebca6b)) ^ UINT32_C(0x13572468);
    return v % MOD_Q0;
}

static uint32_t guard_word(unsigned line, unsigned word) {
    return UINT32_C(0xd15ea5ed) ^ (line * UINT32_C(0x27d4eb2d)) ^ (word * UINT32_C(0x165667b1));
}

static void init_big_window(unsigned len) {
    volatile uint32_t *mem = (volatile uint32_t *)(uintptr_t)MEM_BASE;
    for (unsigned line = 0U; line < TOTAL_LINES; ++line) {
        for (unsigned w = 0U; w < WORDS_PER_LINE; ++w) {
            if (line < len)
                mem[line * WORDS_PER_LINE + w] = data_word(line, w);
            else if (line >= DST_START && line < DST_START + len)
                mem[line * WORDS_PER_LINE + w] = UINT32_C(0xffffffff);
            else
                mem[line * WORDS_PER_LINE + w] = guard_word(line, w);
        }
    }
    clean_lines(0U, TOTAL_LINES);
}

static int verify_big_window(unsigned len) {
    volatile const uint32_t *mem = (volatile const uint32_t *)(uintptr_t)MEM_BASE;
    invalidate_lines(0U, TOTAL_LINES);
    for (unsigned line = 0U; line < TOTAL_LINES; ++line) {
        for (unsigned w = 0U; w < WORDS_PER_LINE; ++w) {
            const uint32_t actual = mem[line * WORDS_PER_LINE + w];
            uint32_t expected;
            if (line < len)
                expected = data_word(line, w);
            else if (line >= DST_START && line < DST_START + len)
                expected = data_word(line - DST_START, w);
            else
                expected = guard_word(line, w);
            if (actual != expected) {
                LOG_ERROR("[HPU][FAIL][chunk] len=%u line=%u word=%u actual=0x%x expected=0x%x\n",
                          len, line, w, actual, expected);
                return 1;
            }
        }
    }
    return 0;
}

static int commit_window(unsigned lines) {
    csr_write(CSR_FAULT, FAULT_VALID);
    csr_write(CSR_IRQ, IRQ_LEVEL);
    csr_write(CSR_IRQ, 0U);
    csr_write(CSR_BASE_LO, (uint32_t)MEM_BASE);
    csr_write(CSR_BASE_HI, (uint32_t)(MEM_BASE >> 32U));
    csr_write(CSR_SIZE_LO, lines);
    csr_write(CSR_SIZE_HI, 0U);
    if (expect_csr(CSR_BASE_LO, (uint32_t)MEM_BASE, UINT32_MAX) != 0 ||
        expect_csr(CSR_BASE_HI, (uint32_t)(MEM_BASE >> 32U), UINT32_C(0xff)) != 0 ||
        expect_csr(CSR_SIZE_LO, lines, UINT32_MAX) != 0 ||
        expect_csr(CSR_SIZE_HI, 0U, 1U) != 0)
        return 1;
    csr_write(CSR_COMMIT, COMMIT);
    return (wait_window(1) != 0 || check_status() != 0) ? 1 : 0;
}

static int wait_and_clear_fault(uint32_t expected_bits, uint32_t mask) {
    uint32_t fault = 0U;
    uint32_t status = 0U;
    unsigned timeout;
    for (timeout = 0U; timeout < TIMEOUT; ++timeout) {
        fault = csr_read(CSR_FAULT);
        if ((fault & FAULT_VALID) != 0U) break;
    }
    if (timeout == TIMEOUT) return 1;
    if ((fault & mask) != expected_bits) {
        LOG_ERROR("[HPU][FAIL][fault-bits] actual=0x%x expected=0x%x mask=0x%x\n",
                  fault, expected_bits, mask);
        return 1;
    }
    csr_write(CSR_FAULT, FAULT_VALID);
    for (timeout = 0U; timeout < TIMEOUT; ++timeout) {
        fault = csr_read(CSR_FAULT);
        status = csr_read(CSR_STATUS);
        if ((fault & FAULT_VALID) == 0U &&
            (status & (STATUS_VALID | STATUS_BUSY | STATUS_FAULT)) == STATUS_VALID)
            break;
    }
    return timeout == TIMEOUT ? 1 : 0;
}

int main(void) {
    static const unsigned chunk_lens[] = {511U, 512U, 513U};
    const char *phase = "chunk-commit";
    case_start(__FILE__);
    (void)result_context(__FILE__, 0U);

    if (commit_window(BIG_WIN_LINES) != 0)
        return failure(__LINE__, phase);

    /* 1. 512 行分块阈值附近：511、512、513 行完整回环与保护区校验。 */
    for (unsigned idx = 0U; idx < sizeof(chunk_lens) / sizeof(chunk_lens[0]); ++idx) {
        const unsigned len = chunk_lens[idx];
        phase = "chunk-loopback";
        init_big_window(len);
        DMA_WORD(HPU_INSN_DLOAD_P0_POLY, SRC_START, len);
        DMA_WORD(HPU_INSN_DSTORE_P0_RELEASE, DST_START, len);
        psync();
        if (wait_irq() != 0 || completion_clear() != 0 || check_status() != 0)
            return failure(__LINE__, phase);
        if (verify_big_window(len) != 0)
            return failure(__LINE__, phase);
    }

    /* 2. 切回 512 行标准窗口，验证 DLOAD len=0 故障与恢复。 */
    phase = "zero-len-dload-fault";
    if (v2_prepare(0U, MOD_Q0, MOD_Q1) != 0)
        return failure(__LINE__, phase);
    if (commit_window(WINDOW_LINES) != 0)
        return failure(__LINE__, phase);
    raw_dload_p0(0U, 0U);
    if (wait_and_clear_fault(FAULT_VALID | FAULT_IS_LOAD,
                             FAULT_VALID | FAULT_IS_LOAD | FAULT_OBJ_LO3) != 0)
        return failure(__LINE__, phase);

    /* 3. DSTORE 跨窗尾越界故障（p1, offset=511, len=2 -> 513 > 512），IS_LOAD 必须为 0。 */
    phase = "dstore-oob-fault";
    if (v2_allow_output(256U, 2U) != 0)
        return failure(__LINE__, phase);
    /* 先在窗外 line 512..515 放置哨兵，验证越界 DSTORE 未泄漏写到窗外。 */
    {
        volatile uint32_t *oob = (volatile uint32_t *)(uintptr_t)(MEM_BASE + (uintptr_t)WINDOW_LINES * LINE_BYTES);
        for (unsigned line = 0U; line < 4U; ++line)
            for (unsigned w = 0U; w < WORDS_PER_LINE; ++w)
                oob[line * WORDS_PER_LINE + w] = guard_word(WINDOW_LINES + line, w);
        clean_lines(WINDOW_LINES, 4U);
    }
    if (dload(P1, LINE_A, 2U) != 0)
        return failure(__LINE__, phase);
    /* 直接发出跨窗尾 DSTORE（保留对象），期望控制器拦截并上报 store fault (IS_LOAD=0, obj=p1)。 */
    DMA_WORD(HPU_INSN_DSTORE_P1_KEEP, WINDOW_LINES - 1U, 2U);
    if (wait_and_clear_fault(FAULT_VALID | (1U << 4),
                             FAULT_VALID | FAULT_IS_LOAD | FAULT_OBJ_LO3) != 0)
        return failure(__LINE__, phase);
    /* 核验窗外哨兵未被污染，且 p1 仍可通过合法 DSTORE 写回正确数据。 */
    phase = "dstore-oob-recovery";
    {
        volatile const uint32_t *oob = (volatile const uint32_t *)(uintptr_t)(MEM_BASE + (uintptr_t)WINDOW_LINES * LINE_BYTES);
        invalidate_lines(WINDOW_LINES, 4U);
        for (unsigned line = 0U; line < 4U; ++line)
            for (unsigned w = 0U; w < WORDS_PER_LINE; ++w)
                if (oob[line * WORDS_PER_LINE + w] != guard_word(WINDOW_LINES + line, w))
                    return failure(__LINE__, phase);
    }
    if (dstore_release(P1, 256U, 2U) != 0)
        return failure(__LINE__, phase);
    psync();
    if (wait_irq() != 0 || completion_clear() != 0 || check_status() != 0)
        return failure(__LINE__, phase);
    if (v2_check_words(phase, 256U, v2_expected(LINE_A),
                       2U * WORDS_PER_LINE, MOD_Q0) != 0 ||
        v2_check_memory("dstore-oob-guard") != 0)
        return failure(__LINE__, phase);

    return case_pass(__FILE__);
}
