#include <hpu/log.h>
#include <hpu/result.h>
#include <hpu/report.h>
#include <hpu/it_v2.h>
#include <hpu/completion.h>

/*
 * 评审意见 Q10：CSR 地址粘连、地址空洞与背靠背读写检查。
 * 模式：定向 MMIO（沿 CPU 实际 TileLink RegRouter 路径）。
 * 说明：
 *   - 有效 CSR 位于 0x08000000..0x0800001c；BASE_HI 有效位宽 8 bit，SIZE_HI 为 1 bit。
 *   - TLDeviceBlockInner 的 4 KiB RegRouter 将 0x20..0xffc 解码为只读 0 / 写忽略空洞。
 *   - 末尾恢复合法窗口并做 1-line 回环，确保寄存器压力后 HPU 仍工作正常。
 */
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

static int verify_shadows(uint32_t base_lo, uint32_t base_hi,
                          uint32_t size_lo, uint32_t size_hi) {
    if (expect_csr(CSR_BASE_LO, base_lo, UINT32_MAX) != 0) return 1;
    if (expect_csr(CSR_BASE_HI, base_hi, UINT32_C(0xff)) != 0) return 1;
    if (expect_csr(CSR_SIZE_LO, size_lo, UINT32_MAX) != 0) return 1;
    if (expect_csr(CSR_SIZE_HI, size_hi, 1U) != 0) return 1;
    return 0;
}

int main(void) {
    static const uint32_t hole_offsets[] = {
        0x20U, 0x24U, 0x28U, 0x3cU, 0x40U, 0x80U, 0x100U, 0x200U, 0x7fcU, 0xffcU
    };
    const char *phase = "data-prepare";
    case_start(__FILE__);
    (void)result_context(__FILE__, 0U);

    if (v2_prepare(0U, MOD_Q0, MOD_Q1) != 0 ||
        v2_allow_output(LINE_OUT, 1U) != 0)
        return failure(__LINE__, phase);

    phase = "clear-old-events";
    csr_write(CSR_FAULT, FAULT_VALID);
    csr_write(CSR_IRQ, IRQ_LEVEL);
    csr_write(CSR_IRQ, 0U);
    if (expect_csr(CSR_FAULT, 0U, FAULT_VALID) != 0 ||
        expect_csr(CSR_IRQ, 0U, IRQ_LEVEL) != 0)
        return failure(__LINE__, phase);

    /* 1. 交叉图案与 Walking-1 写后全读，排除寄存器地址粘连与位粘滞。 */
    phase = "alias-patterns";
    csr_write(CSR_BASE_LO, UINT32_C(0x55aa5500));
    csr_write(CSR_BASE_HI, UINT32_C(0xa5));
    csr_write(CSR_SIZE_LO, UINT32_C(0xaa55aa55));
    csr_write(CSR_SIZE_HI, 1U);
    if (verify_shadows(UINT32_C(0x55aa5500), UINT32_C(0xa5),
                       UINT32_C(0xaa55aa55), 1U) != 0)
        return failure(__LINE__, phase);

    csr_write(CSR_BASE_LO, UINT32_C(0xaa55aa00));
    csr_write(CSR_BASE_HI, UINT32_C(0x5a));
    csr_write(CSR_SIZE_LO, UINT32_C(0x55aa55aa));
    csr_write(CSR_SIZE_HI, 0U);
    if (verify_shadows(UINT32_C(0xaa55aa00), UINT32_C(0x5a),
                       UINT32_C(0x55aa55aa), 0U) != 0)
        return failure(__LINE__, phase);

    phase = "walking-one-base-lo";
    csr_write(CSR_BASE_HI, UINT32_C(0x3c));
    csr_write(CSR_SIZE_LO, UINT32_C(0x2468ace0));
    csr_write(CSR_SIZE_HI, 1U);
    for (unsigned bit = 0U; bit < 32U; ++bit) {
        const uint32_t pat = UINT32_C(1) << bit;
        csr_write(CSR_BASE_LO, pat);
        if (verify_shadows(pat, UINT32_C(0x3c), UINT32_C(0x2468ace0), 1U) != 0)
            return failure(__LINE__, phase);
    }

    phase = "walking-one-base-hi";
    csr_write(CSR_BASE_LO, UINT32_C(0x13579b00));
    csr_write(CSR_SIZE_LO, UINT32_C(0x2468ace0));
    csr_write(CSR_SIZE_HI, 0U);
    for (unsigned bit = 0U; bit < 8U; ++bit) {
        const uint32_t pat = UINT32_C(1) << bit;
        csr_write(CSR_BASE_HI, pat);
        if (verify_shadows(UINT32_C(0x13579b00), pat, UINT32_C(0x2468ace0), 0U) != 0)
            return failure(__LINE__, phase);
    }

    phase = "walking-one-size-lo";
    csr_write(CSR_BASE_LO, UINT32_C(0x13579b00));
    csr_write(CSR_BASE_HI, UINT32_C(0x5a));
    csr_write(CSR_SIZE_HI, 1U);
    for (unsigned bit = 0U; bit < 32U; ++bit) {
        const uint32_t pat = UINT32_C(1) << bit;
        csr_write(CSR_SIZE_LO, pat);
        if (verify_shadows(UINT32_C(0x13579b00), UINT32_C(0x5a), pat, 1U) != 0)
            return failure(__LINE__, phase);
    }

    /* 2. 地址空洞读写：4 KiB RegRouter 空洞读返回 0，写不得污染有效 CSR。 */
    phase = "address-holes";
    csr_write(CSR_BASE_LO, UINT32_C(0x13579b00));
    csr_write(CSR_BASE_HI, UINT32_C(0x3c));
    csr_write(CSR_SIZE_LO, UINT32_C(0x2468ace0));
    csr_write(CSR_SIZE_HI, 1U);
    for (unsigned i = 0U; i < sizeof(hole_offsets) / sizeof(hole_offsets[0]); ++i) {
        const uintptr_t addr = CSR_BASE + hole_offsets[i];
        if (csr_read(addr) != 0U) return failure(__LINE__, phase);
        csr_write(addr, UINT32_C(0xa5a55a5a));
        if (csr_read(addr) != 0U) return failure(__LINE__, phase);
        csr_write(addr, UINT32_MAX);
        if (csr_read(addr) != 0U) return failure(__LINE__, phase);
    }
    if (verify_shadows(UINT32_C(0x13579b00), UINT32_C(0x3c),
                       UINT32_C(0x2468ace0), 1U) != 0)
        return failure(__LINE__, phase);
    if (expect_csr(CSR_FAULT, 0U, FAULT_VALID) != 0 ||
        expect_csr(CSR_IRQ, 0U, IRQ_LEVEL) != 0)
        return failure(__LINE__, phase);

    /* 3. 紧邻背靠背写读（无日志/延迟间隔），检验总线连续提交与采样一致性。 */
    phase = "back-to-back-rw";
    volatile uint32_t *const r_base_lo = (volatile uint32_t *)CSR_BASE_LO;
    volatile uint32_t *const r_base_hi = (volatile uint32_t *)CSR_BASE_HI;
    volatile uint32_t *const r_size_lo = (volatile uint32_t *)CSR_SIZE_LO;
    volatile uint32_t *const r_size_hi = (volatile uint32_t *)CSR_SIZE_HI;
    for (unsigned round = 0U; round < 16U; ++round) {
        const uint32_t bl = UINT32_C(0x87000000) ^ (round * UINT32_C(0x01010100));
        const uint32_t bh = (round * 17U) & UINT32_C(0xff);
        const uint32_t sl = UINT32_C(0x00000200) ^ (round * UINT32_C(0x11111111));
        const uint32_t sh = round & 1U;
        *r_base_lo = bl;
        *r_base_hi = bh;
        *r_size_lo = sl;
        *r_size_hi = sh;
        mem_fence();
        const uint32_t got_bl = *r_base_lo;
        const uint32_t got_bh = *r_base_hi;
        const uint32_t got_sl = *r_size_lo;
        const uint32_t got_sh = *r_size_hi;
        if (got_bl != bl || (got_bh & UINT32_C(0xff)) != bh ||
            got_sl != sl || (got_sh & 1U) != sh)
            return failure(__LINE__, phase);
    }

    /* 4. 恢复合法窗口并跑一次 1-line DMA 回环，证明功能通路完全正常。 */
    phase = "restore-and-loopback";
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
        v2_check_memory("readonly-and-guard") != 0)
        return failure(__LINE__, phase);

    return case_pass(__FILE__);
}
