#include <hpu/log.h>
#include <hpu/result.h>
#include <hpu/report.h>
#include <hpu/encoding.h>
#include <hpu/it_v2.h>
#include <hpu/completion.h>

/*
 * 评审意见 Q7 & Q8：微架构资源释放/重分配竞争、容量大于/等于/小于请求量、
 * bank_mask 受限、对齐碎片及 Bank 5 14 槽边界端到端验证。
 * 依据 HPU_BANK_ALLOCATION_GUIDE.md v1.2 确定性分配规则：
 *   - Bank 0..4 各 8 个 128-line 单元；actual_len=1 占 1 单元，actual_len=129 占 2 对齐连续单元。
 *   - Bank 5 默认 R=4 保留模表，余下 14 个 2-line 小对象槽。
 *   - 分配失败必须置位 FAULT_VALID 且保留已存在对象内容不被破坏。
 */
#define FAULT_IS_LOAD (1U << 1)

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

#define OP_WORD(word_) \
    __asm__ volatile(".word %0" : : "i"((uint32_t)(word_)) : "memory")

static int failure(unsigned source_line, const char *phase) {
    const uint32_t status = csr_read(CSR_STATUS);
    const uint32_t fault = csr_read(CSR_FAULT);
    const uint32_t irq = csr_read(CSR_IRQ);
    LOG_ERROR("[HPU][FAIL] phase=%s source_line=%u status=0x%x fault=0x%x irq=0x%x\n",
              phase, source_line, status, fault, irq);
    return case_fail(__FILE__, source_line);
}

static int run_and_wait(void) {
    psync();
    if (wait_irq() != 0 || completion_clear() != 0 || check_status() != 0)
        return 1;
    return 0;
}

static int expect_alloc_load_fault_and_clear(void) {
    uint32_t fault = 0U;
    uint32_t status = 0U;
    unsigned timeout;
    for (timeout = 0U; timeout < TIMEOUT; ++timeout) {
        fault = csr_read(CSR_FAULT);
        if ((fault & FAULT_VALID) != 0U) break;
    }
    if (timeout == TIMEOUT) return 1;
    /* 检查 VALID 与 IS_LOAD；完整 fault 值保留在日志中，兼容 3-bit/6-bit SoC CSR 镜像。 */
    if ((fault & (FAULT_VALID | FAULT_IS_LOAD)) != (FAULT_VALID | FAULT_IS_LOAD)) {
        LOG_ERROR("[HPU][FAIL][alloc-fault] actual=0x%x\n", fault);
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
    const char *phase = "prepare";
    case_start(__FILE__);
    (void)result_context(__FILE__, 0U);

    if (v2_prepare(0U, MOD_Q0, MOD_Q1) != 0)
        return failure(__LINE__, phase);

    /* 许可全部输出槽位：[256, 264) 用于 Bank0 8 对象，[264, 393) 用于 129-line，[394, 410) 用于复用与小对象。 */
    if (v2_allow_output(256U, 154U) != 0)
        return failure(__LINE__, phase);

    phase = "configure";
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

    /* 1. Q7：紧邻 DSTORE(REL=1) / PFREE 与后续 DLOAD 同 bank 复用压力。 */
    phase = "release-alloc-race";
    for (unsigned round = 0U; round < 4U; ++round) {
        DMA_WORD(HPU_INSN_DLOAD_P0_BANK0, LINE_A + round, 1U);
        DMA_WORD(HPU_INSN_DSTORE_P0_RELEASE, 400U + round, 1U);
        DMA_WORD(HPU_INSN_DLOAD_P1_BANK0, LINE_B + round, 1U);
        DMA_WORD(HPU_INSN_DSTORE_P1_KEEP, 404U + round, 1U);
        OP_WORD(HPU_INSN_PFREE_P1);
        DMA_WORD(HPU_INSN_DLOAD_P2_BANK0, LINE_A + 8U + round, 1U);
        DMA_WORD(HPU_INSN_DSTORE_P2_RELEASE, 408U + (round & 1U), 1U);
    }
    if (run_and_wait() != 0) return failure(__LINE__, phase);
    for (unsigned round = 0U; round < 4U; ++round) {
        if (v2_check_words("race-p0", 400U + round, v2_expected(LINE_A + round),
                           WORDS_PER_LINE, MOD_Q0) != 0 ||
            v2_check_words("race-p1", 404U + round, v2_expected(LINE_B + round),
                           WORDS_PER_LINE, MOD_Q0) != 0)
            return failure(__LINE__, phase);
    }
    if (v2_check_words("race-p2-even", 408U, v2_expected(LINE_A + 10U),
                       WORDS_PER_LINE, MOD_Q0) != 0 ||
        v2_check_words("race-p2-odd", 409U, v2_expected(LINE_A + 11U),
                       WORDS_PER_LINE, MOD_Q0) != 0)
        return failure(__LINE__, phase);

    /* 2. Q8：Bank 0 容量大于/等于/小于（总容量充足但受 mask=0x01 限制）场景。 */
    phase = "bank0-capacity-exact-and-overflow";
    DMA_WORD(HPU_INSN_DLOAD_P0_BANK0, 0U, 1U);
    DMA_WORD(HPU_INSN_DLOAD_P1_BANK0, 1U, 1U);
    DMA_WORD(HPU_INSN_DLOAD_P2_BANK0, 2U, 1U);
    DMA_WORD(HPU_INSN_DLOAD_P3_BANK0, 3U, 1U);
    DMA_WORD(HPU_INSN_DLOAD_P4_BANK0, 4U, 1U);
    DMA_WORD(HPU_INSN_DLOAD_P5_BANK0, 5U, 1U);
    DMA_WORD(HPU_INSN_DLOAD_P6_BANK0, 6U, 1U);
    /* 第 8 个单元：容量恰好等于请求量 (8/8)。 */
    DMA_WORD(HPU_INSN_DLOAD_P7_BANK0, 7U, 1U);
    /* 第 9 个单元：其余 4 个 bank 全空，但 mask=0x01 指向已满的 Bank 0，必须报错并保留 p0..p7。 */
    DMA_WORD(HPU_INSN_DLOAD_P8_BANK0, 8U, 1U);
    if (expect_alloc_load_fault_and_clear() != 0)
        return failure(__LINE__, phase);

    /* 校验 p0..p7 未受分配失败破坏（REL=0 保持驻留供下一阶段碎片测试使用）。 */
    DMA_WORD(HPU_INSN_DSTORE_P0_KEEP, 256U, 1U);
    DMA_WORD(HPU_INSN_DSTORE_P1_KEEP, 257U, 1U);
    DMA_WORD(HPU_INSN_DSTORE_P2_KEEP, 258U, 1U);
    DMA_WORD(HPU_INSN_DSTORE_P3_KEEP, 259U, 1U);
    DMA_WORD(HPU_INSN_DSTORE_P4_KEEP, 260U, 1U);
    DMA_WORD(HPU_INSN_DSTORE_P5_KEEP, 261U, 1U);
    DMA_WORD(HPU_INSN_DSTORE_P6_KEEP, 262U, 1U);
    DMA_WORD(HPU_INSN_DSTORE_P7_KEEP, 263U, 1U);
    if (run_and_wait() != 0) return failure(__LINE__, phase);
    for (unsigned idx = 0U; idx < 8U; ++idx) {
        if (v2_check_words("bank0-keep", 256U + idx, v2_expected(idx),
                           WORDS_PER_LINE, MOD_Q0) != 0)
            return failure(__LINE__, phase);
    }

    /* 3. Q8：对齐碎片限制——释放偶数槽 0/2/4/6（共 512 line 空闲，但无连续 256-line 块）。 */
    phase = "bank0-alignment-fragmentation";
    OP_WORD(HPU_INSN_PFREE_P0);
    OP_WORD(HPU_INSN_PFREE_P2);
    OP_WORD(HPU_INSN_PFREE_P4);
    OP_WORD(HPU_INSN_PFREE_P6);
    /* actual_len=129 需要 2 个对齐连续单元（256 line），应因碎片失败。 */
    DMA_WORD(HPU_INSN_DLOAD_P8_BANK0, 0U, 129U);
    if (expect_alloc_load_fault_and_clear() != 0)
        return failure(__LINE__, phase);
    /* 再释放 p1 使槽 0..1 合并为 256-line 对齐连续区间，重试 129-line 必须成功。 */
    OP_WORD(HPU_INSN_PFREE_P1);
    DMA_WORD(HPU_INSN_DLOAD_P8_BANK0, 0U, 129U);
    DMA_WORD(HPU_INSN_DSTORE_P8_RELEASE, 264U, 129U);
    DMA_WORD(HPU_INSN_DSTORE_P3_RELEASE, 396U, 1U);
    DMA_WORD(HPU_INSN_DSTORE_P5_RELEASE, 397U, 1U);
    DMA_WORD(HPU_INSN_DSTORE_P7_RELEASE, 398U, 1U);
    if (run_and_wait() != 0) return failure(__LINE__, phase);
    if (v2_check_words("frag-p8-129", 264U, v2_expected(0U),
                       129U * WORDS_PER_LINE, 0U) != 0 ||
        v2_check_words("frag-p3", 396U, v2_expected(3U), WORDS_PER_LINE, MOD_Q0) != 0 ||
        v2_check_words("frag-p5", 397U, v2_expected(5U), WORDS_PER_LINE, MOD_Q0) != 0 ||
        v2_check_words("frag-p7", 398U, v2_expected(7U), WORDS_PER_LINE, MOD_Q0) != 0)
        return failure(__LINE__, phase);

    /* 4. Q8：Bank 5 小对象 14 槽容量边界（R=4 模表 + 14 个 2-line 槽，第 15 个失败后释放重试）。 */
    phase = "bank5-small-capacity";
    DMA_WORD(HPU_INSN_DLOAD_P0_MOD, LINE_MOD, 1U);
    DMA_WORD(HPU_INSN_DLOAD_P10_SMALL, LINE_A + 0U, 2U);
    DMA_WORD(HPU_INSN_DLOAD_P11_SMALL, LINE_A + 2U, 2U);
    DMA_WORD(HPU_INSN_DLOAD_P12_SMALL, LINE_A + 4U, 2U);
    DMA_WORD(HPU_INSN_DLOAD_P13_SMALL, LINE_A + 6U, 2U);
    DMA_WORD(HPU_INSN_DLOAD_P14_SMALL, LINE_A + 8U, 2U);
    DMA_WORD(HPU_INSN_DLOAD_P15_SMALL, LINE_A + 10U, 2U);
    DMA_WORD(HPU_INSN_DLOAD_P16_SMALL, LINE_A + 12U, 2U);
    DMA_WORD(HPU_INSN_DLOAD_P17_SMALL, LINE_A + 14U, 2U);
    DMA_WORD(HPU_INSN_DLOAD_P18_SMALL, LINE_A + 16U, 2U);
    DMA_WORD(HPU_INSN_DLOAD_P19_SMALL, LINE_A + 18U, 2U);
    DMA_WORD(HPU_INSN_DLOAD_P20_SMALL, LINE_A + 20U, 2U);
    DMA_WORD(HPU_INSN_DLOAD_P21_SMALL, LINE_A + 22U, 2U);
    DMA_WORD(HPU_INSN_DLOAD_P22_SMALL, LINE_A + 24U, 2U);
    DMA_WORD(HPU_INSN_DLOAD_P23_SMALL, LINE_A + 26U, 2U);
    /* 第 15 个小对象超出 Bank 5 容量，必须报错。 */
    DMA_WORD(HPU_INSN_DLOAD_P24_SMALL, LINE_A + 28U, 2U);
    if (expect_alloc_load_fault_and_clear() != 0)
        return failure(__LINE__, phase);
    /* 释放 p23 后同槽分配 p24 成功并写回校验。 */
    OP_WORD(HPU_INSN_PFREE_P23);
    DMA_WORD(HPU_INSN_DLOAD_P24_SMALL, LINE_A + 28U, 2U);
    DMA_WORD(HPU_INSN_DSTORE_P24_RELEASE, 394U, 2U);
    OP_WORD(HPU_INSN_PFREE_P10);
    OP_WORD(HPU_INSN_PFREE_P11);
    OP_WORD(HPU_INSN_PFREE_P12);
    OP_WORD(HPU_INSN_PFREE_P13);
    OP_WORD(HPU_INSN_PFREE_P14);
    OP_WORD(HPU_INSN_PFREE_P15);
    OP_WORD(HPU_INSN_PFREE_P16);
    OP_WORD(HPU_INSN_PFREE_P17);
    OP_WORD(HPU_INSN_PFREE_P18);
    OP_WORD(HPU_INSN_PFREE_P19);
    OP_WORD(HPU_INSN_PFREE_P20);
    OP_WORD(HPU_INSN_PFREE_P21);
    OP_WORD(HPU_INSN_PFREE_P22);
    OP_WORD(HPU_INSN_PFREE_P0);
    if (run_and_wait() != 0) return failure(__LINE__, phase);
    if (v2_check_words("bank5-p24", 394U, v2_expected(LINE_A + 28U),
                       2U * WORDS_PER_LINE, MOD_Q0) != 0 ||
        v2_check_memory("readonly-and-guard") != 0)
        return failure(__LINE__, phase);

    return case_pass(__FILE__);
}
