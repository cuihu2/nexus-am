#include <hpu/log.h>
#include <hpu/result.h>
#include <hpu/report.h>
#include <hpu/encoding.h>
#include <hpu/it_v2.h>
#include <hpu/completion.h>

/*
 * 评审意见 Q2：v1.2 64 对象 ISA 指令参数字段分解覆盖。
 * 覆盖内容（所有机器字均来自 inline-asm v1.2 编码器，不手拼指令）：
 *   1. 6-bit 对象号边界：p0 / p7 / p8 / p31 / p32 / p62 / p63；
 *   2. imm8 边界：0 / 1 / 64 (0x40, bit[15:14]=01) / 127 / 192 (0xc0, bit[15:14]=11) / 255；
 *      确认立即数高位不被误译为在线 PMUL MODE；
 *   3. DMA {MOD, CP, bank_mask} 与 {REL, CP}：单 bank mask 0x01/0x02/0x04/0x08/0x10、
 *      Bank 5 小对象 mask=0x20 + CP=1、DLOAD CP=1、DSTORE REL=0 保留复用及 REL=1 释放 + CP=1；
 *   4. PMODLD 多模上下文切换（mod_id=0 / mod_id=6）。
 */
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

#define OP_WORD(word_)                                                      \
    __asm__ volatile(".word %0" : : "i"((uint32_t)(word_)) : "memory")

static int failure(unsigned source_line, const char *phase) {
    const uint32_t status = csr_read(CSR_STATUS);
    const uint32_t fault = csr_read(CSR_FAULT);
    const uint32_t irq = csr_read(CSR_IRQ);
    LOG_ERROR("[HPU][FAIL] phase=%s source_line=%u status=0x%x fault=0x%x irq=0x%x\n",
              phase, source_line, status, fault, irq);
    return case_fail(__FILE__, source_line);
}

static uint32_t ref_add(uint32_t a, uint32_t b, uint32_t q) {
    uint64_t s = (uint64_t)a + (uint64_t)b;
    return (uint32_t)(s >= q ? s - q : s);
}

static uint32_t ref_mul(uint32_t a, uint32_t b, uint32_t q) {
    return (uint32_t)(((uint64_t)a * (uint64_t)b) % q);
}

static int run_and_wait(void) {
    psync();
    if (wait_irq() != 0 || completion_clear() != 0 || check_status() != 0)
        return 1;
    return 0;
}

static int issue_pmul_imm(unsigned imm) {
    switch (imm) {
    case 0U:   OP_WORD(HPU_INSN_PMUL_IMM0_P2_P0); return 0;
    case 1U:   OP_WORD(HPU_INSN_PMUL_IMM1_P2_P0); return 0;
    case 64U:  OP_WORD(HPU_INSN_PMUL_IMM64_P2_P0); return 0;
    case 127U: OP_WORD(HPU_INSN_PMUL_IMM127_P2_P0); return 0;
    case 192U: OP_WORD(HPU_INSN_PMUL_IMM192_P2_P0); return 0;
    case 255U: OP_WORD(HPU_INSN_PMUL_IMM255_P2_P0); return 0;
    default:   return 1;
    }
}

static int issue_pmac_imm(unsigned imm) {
    switch (imm) {
    case 0U:   OP_WORD(HPU_INSN_PMAC_IMM0_P2_P0); return 0;
    case 1U:   OP_WORD(HPU_INSN_PMAC_IMM1_P2_P0); return 0;
    case 64U:  OP_WORD(HPU_INSN_PMAC_IMM64_P2_P0); return 0;
    case 127U: OP_WORD(HPU_INSN_PMAC_IMM127_P2_P0); return 0;
    case 192U: OP_WORD(HPU_INSN_PMAC_IMM192_P2_P0); return 0;
    case 255U: OP_WORD(HPU_INSN_PMAC_IMM255_P2_P0); return 0;
    default:   return 1;
    }
}

int main(void) {
    enum { FIELD_LINES = 2U, FIELD_WORDS = FIELD_LINES * WORDS_PER_LINE };
    static const unsigned imm_list[] = {0U, 1U, 64U, 127U, 192U, 255U};
    uint32_t expected[FIELD_WORDS];
    const char *phase = "prepare";
    case_start(__FILE__);
    (void)result_context(__FILE__, 0U);

    if (v2_prepare(1U, MOD_Q0, MOD_Q1) != 0)
        return failure(__LINE__, phase);

    csr_write(CSR_FAULT, FAULT_VALID);
    csr_write(CSR_IRQ, IRQ_LEVEL);
    csr_write(CSR_IRQ, 0U);
    csr_write(CSR_BASE_LO, (uint32_t)MEM_BASE);
    csr_write(CSR_BASE_HI, (uint32_t)(MEM_BASE >> 32U));
    csr_write(CSR_SIZE_LO, WINDOW_LINES);
    csr_write(CSR_SIZE_HI, 0U);
    csr_write(CSR_COMMIT, COMMIT);
    if (wait_window(1) != 0 || check_status() != 0)
        return failure(__LINE__, phase);

    /* 1. 高位 6-bit 对象号 (p31/p32/p62/p63/p8) 算术与生命周期检查。 */
    phase = "high-object-ids";
    if (v2_allow_output(256U, FIELD_LINES) != 0 ||
        v2_allow_output(260U, FIELD_LINES) != 0 ||
        v2_allow_output(264U, FIELD_LINES) != 0)
        return failure(__LINE__, phase);
    if (dload_mod(LINE_MOD, 1U) != 0 || pmodld(0U) != 0)
        return failure(__LINE__, phase);
    DMA_WORD(HPU_INSN_DLOAD_P31_POLY, LINE_A, FIELD_LINES);
    DMA_WORD(HPU_INSN_DLOAD_P32_POLY, LINE_B, FIELD_LINES);
    OP_WORD(HPU_INSN_PADD_P63_P31_P32);
    OP_WORD(HPU_INSN_PSUB_P62_P63_P32);
    OP_WORD(HPU_INSN_PMUL_P8_P31_P32);
    DMA_WORD(HPU_INSN_DSTORE_P63_RELEASE, 256U, FIELD_LINES);
    DMA_WORD(HPU_INSN_DSTORE_P62_RELEASE, 260U, FIELD_LINES);
    DMA_WORD(HPU_INSN_DSTORE_P8_RELEASE, 264U, FIELD_LINES);
    OP_WORD(HPU_INSN_PFREE_P31);
    OP_WORD(HPU_INSN_PFREE_P32);
    if (run_and_wait() != 0) return failure(__LINE__, phase);

    const uint32_t *a = v2_expected(LINE_A);
    const uint32_t *b = v2_expected(LINE_B);
    for (unsigned i = 0U; i < FIELD_WORDS; ++i)
        expected[i] = ref_add(a[i], b[i], MOD_Q0);
    if (v2_check_words("p63-padd", 256U, expected, FIELD_WORDS, MOD_Q0) != 0)
        return failure(__LINE__, phase);
    if (v2_check_words("p62-psub", 260U, a, FIELD_WORDS, MOD_Q0) != 0)
        return failure(__LINE__, phase);
    for (unsigned i = 0U; i < FIELD_WORDS; ++i)
        expected[i] = ref_mul(a[i], b[i], MOD_Q0);
    if (v2_check_words("p8-pmul", 264U, expected, FIELD_WORDS, MOD_Q0) != 0)
        return failure(__LINE__, phase);

    /* 2. imm8 完整边界矩阵 (0/1/64/127/192/255)，核验 [15:14] 不与 MODE 冲突。 */
    phase = "imm8-matrix";
    if (v2_allow_output(268U, FIELD_LINES) != 0 ||
        v2_allow_output(272U, FIELD_LINES) != 0)
        return failure(__LINE__, phase);
    for (unsigned idx = 0U; idx < sizeof(imm_list) / sizeof(imm_list[0]); ++idx) {
        const unsigned imm = imm_list[idx];
        if (dload(P0, LINE_A, FIELD_LINES) != 0) return failure(__LINE__, phase);
        if (issue_pmul_imm(imm) != 0) return failure(__LINE__, phase);
        if (dstore_release(P2, 268U, FIELD_LINES) != 0) return failure(__LINE__, phase);
        if (dload(P2, LINE_B, FIELD_LINES) != 0) return failure(__LINE__, phase);
        if (issue_pmac_imm(imm) != 0) return failure(__LINE__, phase);
        if (dstore_release(P2, 272U, FIELD_LINES) != 0 ||
            pfree(P0) != 0)
            return failure(__LINE__, phase);
        if (run_and_wait() != 0) return failure(__LINE__, phase);
        for (unsigned i = 0U; i < FIELD_WORDS; ++i)
            expected[i] = ref_mul(a[i], imm, MOD_Q0);
        if (v2_check_words("pmul-imm", 268U, expected, FIELD_WORDS, MOD_Q0) != 0)
            return failure(__LINE__, phase);
        for (unsigned i = 0U; i < FIELD_WORDS; ++i)
            expected[i] = ref_add(b[i], ref_mul(a[i], imm, MOD_Q0), MOD_Q0);
        if (v2_check_words("pmac-imm", 272U, expected, FIELD_WORDS, MOD_Q0) != 0)
            return failure(__LINE__, phase);
    }

    /* 3. DMA bank_mask (Bank 0..4 及 Bank 5 小对象)、CP=1 与 DSTORE REL=0/1 保留释放。 */
    phase = "dma-mask-cp-rel";
    if (v2_allow_output(276U, 16U) != 0) return failure(__LINE__, phase);
    DMA_WORD(HPU_INSN_DLOAD_P0_BANK0, LINE_A, 1U);
    DMA_WORD(HPU_INSN_DSTORE_P0_KEEP, 276U, 1U);
    DMA_WORD(HPU_INSN_DSTORE_P0_KEEP_CP1, 277U, 1U);
    DMA_WORD(HPU_INSN_DSTORE_P0_RELEASE_CP1, 278U, 1U);

    DMA_WORD(HPU_INSN_DLOAD_P0_BANK1, LINE_A + 1U, 1U);
    DMA_WORD(HPU_INSN_DSTORE_P0_RELEASE, 279U, 1U);
    DMA_WORD(HPU_INSN_DLOAD_P0_BANK2, LINE_A + 2U, 1U);
    DMA_WORD(HPU_INSN_DSTORE_P0_RELEASE, 280U, 1U);
    DMA_WORD(HPU_INSN_DLOAD_P0_BANK3, LINE_A + 3U, 1U);
    DMA_WORD(HPU_INSN_DSTORE_P0_RELEASE, 281U, 1U);
    DMA_WORD(HPU_INSN_DLOAD_P0_BANK4, LINE_A + 4U, 1U);
    DMA_WORD(HPU_INSN_DSTORE_P0_RELEASE, 282U, 1U);
    DMA_WORD(HPU_INSN_DLOAD_P0_CP1, LINE_A + 5U, 1U);
    DMA_WORD(HPU_INSN_DSTORE_P0_RELEASE_CP1, 283U, 1U);
    /* Bank 5 两条 line 小对象 (mask=0x20, CP=1) 装入与写回释放。 */
    DMA_WORD(HPU_INSN_DLOAD_P10_SMALL, LINE_B, 2U);
    DMA_WORD(HPU_INSN_DSTORE_P10_RELEASE_CP1, 284U, 2U);
    if (run_and_wait() != 0) return failure(__LINE__, phase);

    if (v2_check_words("rel0-1", 276U, v2_expected(LINE_A), WORDS_PER_LINE, MOD_Q0) != 0 ||
        v2_check_words("rel0-cp1", 277U, v2_expected(LINE_A), WORDS_PER_LINE, MOD_Q0) != 0 ||
        v2_check_words("rel1-cp1", 278U, v2_expected(LINE_A), WORDS_PER_LINE, MOD_Q0) != 0 ||
        v2_check_words("bank1", 279U, v2_expected(LINE_A + 1U), WORDS_PER_LINE, MOD_Q0) != 0 ||
        v2_check_words("bank2", 280U, v2_expected(LINE_A + 2U), WORDS_PER_LINE, MOD_Q0) != 0 ||
        v2_check_words("bank3", 281U, v2_expected(LINE_A + 3U), WORDS_PER_LINE, MOD_Q0) != 0 ||
        v2_check_words("bank4", 282U, v2_expected(LINE_A + 4U), WORDS_PER_LINE, MOD_Q0) != 0 ||
        v2_check_words("dload-cp1", 283U, v2_expected(LINE_A + 5U), WORDS_PER_LINE, MOD_Q0) != 0 ||
        v2_check_words("bank5-small", 284U, v2_expected(LINE_B), 2U * WORDS_PER_LINE, MOD_Q0) != 0)
        return failure(__LINE__, phase);

    /* 4. PMODLD 上下文切换 (mod_id=0 -> mod_id=6)。 */
    phase = "pmodld-switch";
    if (v2_allow_output(296U, FIELD_LINES) != 0) return failure(__LINE__, phase);
    if (pmodld(6U) != 0 ||
        dload(P0, LINE_A, FIELD_LINES) != 0 ||
        dload(P1, LINE_B, FIELD_LINES) != 0 ||
        op_add(P2, P0, P1) != 0 ||
        dstore_release(P2, 296U, FIELD_LINES) != 0 ||
        pfree(P0) != 0 || pfree(P1) != 0 || pfree(P4) != 0)
        return failure(__LINE__, phase);
    if (run_and_wait() != 0) return failure(__LINE__, phase);
    for (unsigned i = 0U; i < FIELD_WORDS; ++i)
        expected[i] = ref_add(a[i], b[i], MOD_Q1);
    if (v2_check_words("pmodld-q1", 296U, expected, FIELD_WORDS, MOD_Q1) != 0 ||
        v2_check_memory("readonly-and-guard") != 0)
        return failure(__LINE__, phase);

    return case_pass(__FILE__);
}
