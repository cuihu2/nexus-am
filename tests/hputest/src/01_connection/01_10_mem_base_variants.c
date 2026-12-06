#include <hpu/log.h>
#include <hpu/result.h>
#include <hpu/report.h>
#include <hpu/it_v2.h>
#include <hpu/completion.h>

/*
 * 评审意见 Q5：HPU_MEM_BASE 多粒度基地址切换、未对齐影子值、非零 BASE_HI 与 40-bit 边界故障恢复。
 * 说明：
 *   - 实际 DDR 访存仅落在有效窗口 [MEM_BASE, MEM_BASE + 512*256B)，避免对未映射高物理地址发起 DMA 挂死总线。
 *   - 对 BASE_HI=0xff / BASE_LO=0xffffff00（40-bit 空间顶端）验证配置提交及越界 fault/W1C 恢复；
 *     40-bit 内部 base+offset 进位回绕问题另见 VERIFICATION_REVIEW_GAPS.md（RTL 需检查 hpu_controller.sv:842）。
 */
#define FAULT_IS_LOAD (1U << 1)
#define FAULT_OBJ_LO3 (7U << 4)

static int failure(unsigned source_line, const char *phase) {
    const uint32_t status = csr_read(CSR_STATUS);
    const uint32_t fault = csr_read(CSR_FAULT);
    const uint32_t irq = csr_read(CSR_IRQ);
    const uint32_t base_lo = csr_read(CSR_BASE_LO);
    const uint32_t base_hi = csr_read(CSR_BASE_HI);
    const uint32_t size_lo = csr_read(CSR_SIZE_LO);
    const uint32_t size_hi = csr_read(CSR_SIZE_HI);
    LOG_ERROR("[HPU][FAIL] phase=%s source_line=%u status=0x%x fault=0x%x irq=0x%x\n",
              phase, source_line, status, fault, irq);
    LOG_ERROR("[HPU][FAIL][window-shadow] base_hi=0x%x base_lo=0x%x "
              "size_hi=0x%x size_lo=0x%x\n", base_hi, base_lo, size_hi, size_lo);
    return case_fail(__FILE__, source_line);
}

int main(void) {
    static const struct {
        unsigned base_line;
        unsigned win_lines;
        uint32_t delta;
    } windows[] = {
        {0U, 512U, 1U},       /* MEM_BASE + 0x0 */
        {1U, 256U, 3U},       /* MEM_BASE + 0x100 (1 line) */
        {16U, 256U, 7U},      /* MEM_BASE + 0x1000 (4 KiB) */
        {256U, 256U, 13U}     /* MEM_BASE + 0x10000 (64 KiB) */
    };
    static const uint32_t unaligned_bases[] = {
        UINT32_C(0x87000004), UINT32_C(0x8700003c), UINT32_C(0x870000fc)
    };
    static const uint32_t high_bytes[] = {
        UINT32_C(0x01), UINT32_C(0x55), UINT32_C(0xaa), UINT32_C(0xff)
    };
    uint32_t canary[WORDS_PER_LINE];
    const char *phase = "data-prepare";
    case_start(__FILE__);
    (void)result_context(__FILE__, 0U);

    if (v2_prepare(0U, MOD_Q0, MOD_Q1) != 0)
        return failure(__LINE__, phase);

    phase = "clear-old-events";
    csr_write(CSR_FAULT, FAULT_VALID);
    csr_write(CSR_IRQ, IRQ_LEVEL);
    csr_write(CSR_IRQ, 0U);
    if (expect_csr(CSR_FAULT, 0U, FAULT_VALID) != 0 ||
        expect_csr(CSR_IRQ, 0U, IRQ_LEVEL) != 0)
        return failure(__LINE__, phase);

    /* 1. 多粒度有效基址切换：每个窗口在相对 line 0 放不同 canary，相对 line 2 写回。 */
    for (unsigned round = 0U; round < sizeof(windows) / sizeof(windows[0]); ++round) {
        const unsigned base_line = windows[round].base_line;
        const unsigned dst_phys = base_line + 2U;
        const uintptr_t base_addr = MEM_BASE + (uintptr_t)base_line * LINE_BYTES;
        phase = "base-sweep-prepare";
        if (v2_prepare(0U, MOD_Q0, MOD_Q1) != 0)
            return failure(__LINE__, phase);
        for (unsigned w = 0U; w < WORDS_PER_LINE; ++w)
            canary[w] = (uint32_t)(((uint64_t)v2_expected(LINE_A)[w] +
                                    windows[round].delta + w) % MOD_Q0);
        if (v2_copy(base_line, canary, WORDS_PER_LINE) != 0 ||
            v2_allow_output(dst_phys, 1U) != 0)
            return failure(__LINE__, phase);

        phase = "base-sweep-commit";
        csr_write(CSR_BASE_LO, (uint32_t)base_addr);
        csr_write(CSR_BASE_HI, (uint32_t)(base_addr >> 32U));
        csr_write(CSR_SIZE_LO, windows[round].win_lines);
        csr_write(CSR_SIZE_HI, 0U);
        if (expect_csr(CSR_BASE_LO, (uint32_t)base_addr, UINT32_MAX) != 0 ||
            expect_csr(CSR_BASE_HI, (uint32_t)(base_addr >> 32U), UINT32_C(0xff)) != 0 ||
            expect_csr(CSR_SIZE_LO, windows[round].win_lines, UINT32_MAX) != 0 ||
            expect_csr(CSR_SIZE_HI, 0U, 1U) != 0)
            return failure(__LINE__, phase);
        csr_write(CSR_COMMIT, COMMIT);
        if (wait_window(1) != 0 || check_status() != 0)
            return failure(__LINE__, phase);

        phase = "base-sweep-dma";
        if (dload(P0, 0U, 1U) != 0 ||
            dstore_release(P0, 2U, 1U) != 0)
            return failure(__LINE__, phase);
        psync();
        if (wait_irq() != 0 || completion_clear() != 0 || check_status() != 0)
            return failure(__LINE__, phase);
        if (v2_check_words("base-sweep-check", dst_phys, canary,
                           WORDS_PER_LINE, MOD_Q0) != 0 ||
            v2_check_memory("base-sweep-guard") != 0)
            return failure(__LINE__, phase);
    }

    /* 2. 未对齐 BASE_LO 与非零 BASE_HI[7:0] 影子寄存器写入/读回检查。 */
    phase = "unaligned-and-high-shadow";
    for (unsigned i = 0U; i < sizeof(unaligned_bases) / sizeof(unaligned_bases[0]); ++i) {
        const uint32_t bh = high_bytes[i];
        csr_write(CSR_BASE_LO, unaligned_bases[i]);
        csr_write(CSR_BASE_HI, bh);
        csr_write(CSR_SIZE_LO, 16U);
        csr_write(CSR_SIZE_HI, 0U);
        if (expect_csr(CSR_BASE_LO, unaligned_bases[i], UINT32_MAX) != 0 ||
            expect_csr(CSR_BASE_HI, bh, UINT32_C(0xff)) != 0 ||
            expect_csr(CSR_SIZE_LO, 16U, UINT32_MAX) != 0 ||
            expect_csr(CSR_SIZE_HI, 0U, 1U) != 0)
            return failure(__LINE__, phase);
    }

    /* 3. 40-bit 顶端非零 BASE_HI (0xff_ffffff00, size=2) 提交及越界 fault 恢复。 */
    phase = "high40-commit-and-fault";
    if (v2_prepare(0U, MOD_Q0, MOD_Q1) != 0)
        return failure(__LINE__, phase);
    csr_write(CSR_BASE_LO, UINT32_C(0xffffff00));
    csr_write(CSR_BASE_HI, UINT32_C(0xff));
    csr_write(CSR_SIZE_LO, 2U);
    csr_write(CSR_SIZE_HI, 0U);
    if (expect_csr(CSR_BASE_LO, UINT32_C(0xffffff00), UINT32_MAX) != 0 ||
        expect_csr(CSR_BASE_HI, UINT32_C(0xff), UINT32_C(0xff)) != 0 ||
        expect_csr(CSR_SIZE_LO, 2U, UINT32_MAX) != 0)
        return failure(__LINE__, phase);
    csr_write(CSR_COMMIT, COMMIT);
    if (wait_window(1) != 0 || check_status() != 0)
        return failure(__LINE__, phase);
    /* offset=2 >= size=2，在窗口范围检查处拦截并产生 load/p0 fault，不向外发非法高址 AXI。 */
    raw_dload_p0(2U, 1U);
    {
        uint32_t fault = 0U;
        uint32_t status = 0U;
        unsigned timeout;
        for (timeout = 0U; timeout < TIMEOUT; ++timeout) {
            fault = csr_read(CSR_FAULT);
            if ((fault & FAULT_VALID) != 0U) break;
        }
        if (timeout == TIMEOUT) return failure(__LINE__, phase);
        if ((fault & (FAULT_VALID | FAULT_IS_LOAD | FAULT_OBJ_LO3)) !=
            (FAULT_VALID | FAULT_IS_LOAD))
            return failure(__LINE__, phase);
        csr_write(CSR_FAULT, FAULT_VALID);
        for (timeout = 0U; timeout < TIMEOUT; ++timeout) {
            fault = csr_read(CSR_FAULT);
            status = csr_read(CSR_STATUS);
            if ((fault & FAULT_VALID) == 0U &&
                (status & (STATUS_VALID | STATUS_BUSY | STATUS_FAULT)) == STATUS_VALID)
                break;
        }
        if (timeout == TIMEOUT) return failure(__LINE__, phase);
    }

    /* 4. 切回正常窗口并校验回环与只读区无损。 */
    phase = "restore-after-high40";
    if (v2_allow_output(LINE_OUT, 1U) != 0) return failure(__LINE__, phase);
    csr_write(CSR_BASE_LO, (uint32_t)MEM_BASE);
    csr_write(CSR_BASE_HI, (uint32_t)(MEM_BASE >> 32U));
    csr_write(CSR_SIZE_LO, WINDOW_LINES);
    csr_write(CSR_SIZE_HI, 0U);
    csr_write(CSR_COMMIT, COMMIT);
    if (wait_window(1) != 0 || check_status() != 0)
        return failure(__LINE__, phase);
    if (dload(P0, LINE_A, 1U) != 0 ||
        dstore_release(P0, LINE_OUT, 1U) != 0)
        return failure(__LINE__, phase);
    psync();
    if (wait_irq() != 0 || completion_clear() != 0 || check_status() != 0)
        return failure(__LINE__, phase);
    if (v2_check_words(phase, LINE_OUT, v2_expected(LINE_A),
                       WORDS_PER_LINE, MOD_Q0) != 0 ||
        v2_check_memory("restore-guard") != 0)
        return failure(__LINE__, phase);

    return case_pass(__FILE__);
}
