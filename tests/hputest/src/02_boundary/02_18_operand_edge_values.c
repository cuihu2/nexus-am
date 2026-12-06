#include <hpu/log.h>
#include <hpu/result.h>
#include <hpu/report.h>
#include <hpu/encoding.h>
#include <hpu/it_v2.h>
#include <hpu/completion.h>

/*
 * 评审意见 Q3：计算操作数特殊值与边界值定向覆盖。
 * 显式构造 0、1、2、q/2、(q-1)/2、q-2、q-1 的关键配对，覆盖：
 *   - PADD 进位/回绕：(q-1)+1=0、(q-1)+(q-1)=q-2、q/2+(q-1)/2+1；
 *   - PSUB 借位：0-1=q-1、0-(q-1)=1、1-(q-1)=2、(q-2)-(q-1)=q-1；
 *   - PMUL 极值 Barrett 归约：(q-1)*(q-1)=1、(q-2)*(q-1)=2、(q/2)*(q-1)；
 *   - PMAC 累加器边界（初始 0/1/q-1 叠加极值乘积）与 imm8 边界（0/1/64/192/255）。
 */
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

static uint32_t ref_add(uint32_t a, uint32_t b, uint32_t q) {
    uint64_t s = (uint64_t)a + (uint64_t)b;
    return (uint32_t)(s >= q ? s - q : s);
}

static uint32_t ref_sub(uint32_t a, uint32_t b, uint32_t q) {
    return a >= b ? (a - b) : (a + q - b);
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

int main(void) {
    enum { EDGE_LINES = 64U, EDGE_WORDS = EDGE_LINES * WORDS_PER_LINE };
    static uint32_t vec_a[EDGE_WORDS];
    static uint32_t vec_b[EDGE_WORDS];
    static uint32_t vec_c[EDGE_WORDS];
    static uint32_t expected[EDGE_WORDS];
    const uint32_t q = MOD_Q0;
    const uint32_t vals[8] = {
        0U, 1U, 2U, q / 2U, (q / 2U) + 1U, q - 2U, q - 1U, q - 3U
    };
    const char *phase = "prepare-vectors";
    case_start(__FILE__);
    (void)result_context(__FILE__, 0U);

    if (v2_prepare(0U, MOD_Q0, MOD_Q1) != 0)
        return failure(__LINE__, phase);

    /* 前 64 个系数覆盖 8x8 全部特殊值笛卡尔积，其余系数做确定性极值交错填充。 */
    for (unsigned i = 0U; i < EDGE_WORDS; ++i) {
        if (i < 64U) {
            vec_a[i] = vals[i >> 3U];
            vec_b[i] = vals[i & 7U];
            vec_c[i] = vals[(i + 5U) & 7U];
        } else {
            vec_a[i] = vals[(i * 3U + 1U) & 7U];
            vec_b[i] = vals[(i * 5U + 6U) & 7U];
            vec_c[i] = vals[(i * 7U + 2U) & 7U];
        }
    }
    if (v2_copy(LINE_A, vec_a, EDGE_WORDS) != 0 ||
        v2_copy(LINE_B, vec_b, EDGE_WORDS) != 0 ||
        v2_copy(LINE_SCRATCH, vec_c, EDGE_WORDS) != 0 ||
        v2_allow_output(LINE_OUT, EDGE_LINES) != 0 ||
        v2_allow_output(LINE_OUT_B, EDGE_LINES) != 0)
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

    if (dload_mod(LINE_MOD, 1U) != 0 || pmodld(0U) != 0 ||
        dload(P0, LINE_A, EDGE_LINES) != 0 ||
        dload(P1, LINE_B, EDGE_LINES) != 0)
        return failure(__LINE__, phase);

    /* 1. PADD & PSUB 全边界向量校验。 */
    phase = "padd-psub-edge";
    if (op_add(P2, P0, P1) != 0 ||
        dstore_release(P2, LINE_OUT, EDGE_LINES) != 0 ||
        op_sub(P2, P0, P1) != 0 ||
        dstore_release(P2, LINE_OUT_B, EDGE_LINES) != 0)
        return failure(__LINE__, phase);
    if (run_and_wait() != 0) return failure(__LINE__, phase);

    for (unsigned i = 0U; i < EDGE_WORDS; ++i)
        expected[i] = ref_add(vec_a[i], vec_b[i], q);
    if (v2_check_words("padd-edge", LINE_OUT, expected, EDGE_WORDS, q) != 0)
        return failure(__LINE__, phase);
    for (unsigned i = 0U; i < EDGE_WORDS; ++i)
        expected[i] = ref_sub(vec_a[i], vec_b[i], q);
    if (v2_check_words("psub-edge", LINE_OUT_B, expected, EDGE_WORDS, q) != 0)
        return failure(__LINE__, phase);

    /* 2. PMUL & PMAC 极值乘法归约与累加进位校验。 */
    phase = "pmul-pmac-edge";
    if (op_mul(P2, P0, P1) != 0 ||
        dstore_release(P2, LINE_OUT, EDGE_LINES) != 0 ||
        dload(P2, LINE_SCRATCH, EDGE_LINES) != 0 ||
        op_mac(P2, P0, P1) != 0 ||
        dstore_release(P2, LINE_OUT_B, EDGE_LINES) != 0)
        return failure(__LINE__, phase);
    if (run_and_wait() != 0) return failure(__LINE__, phase);

    for (unsigned i = 0U; i < EDGE_WORDS; ++i)
        expected[i] = ref_mul(vec_a[i], vec_b[i], q);
    if (v2_check_words("pmul-edge", LINE_OUT, expected, EDGE_WORDS, q) != 0)
        return failure(__LINE__, phase);
    for (unsigned i = 0U; i < EDGE_WORDS; ++i)
        expected[i] = ref_add(vec_c[i], ref_mul(vec_a[i], vec_b[i], q), q);
    if (v2_check_words("pmac-edge", LINE_OUT_B, expected, EDGE_WORDS, q) != 0)
        return failure(__LINE__, phase);

    /* 3. PMUL/PMAC 立即数极值 (imm8 = 0, 1, 64, 192, 255) 叠加边界操作数。 */
    phase = "imm-edge";
    static const unsigned imms[] = {0U, 1U, 64U, 192U, 255U};
    for (unsigned k = 0U; k < sizeof(imms) / sizeof(imms[0]); ++k) {
        const unsigned imm = imms[k];
        switch (imm) {
        case 0U:   OP_WORD(HPU_INSN_PMUL_IMM0_P2_P0); break;
        case 1U:   OP_WORD(HPU_INSN_PMUL_IMM1_P2_P0); break;
        case 64U:  OP_WORD(HPU_INSN_PMUL_IMM64_P2_P0); break;
        case 192U: OP_WORD(HPU_INSN_PMUL_IMM192_P2_P0); break;
        case 255U: OP_WORD(HPU_INSN_PMUL_IMM255_P2_P0); break;
        default:   return failure(__LINE__, phase);
        }
        if (dstore_release(P2, LINE_OUT, EDGE_LINES) != 0 ||
            dload(P2, LINE_SCRATCH, EDGE_LINES) != 0)
            return failure(__LINE__, phase);
        switch (imm) {
        case 0U:   OP_WORD(HPU_INSN_PMAC_IMM0_P2_P0); break;
        case 1U:   OP_WORD(HPU_INSN_PMAC_IMM1_P2_P0); break;
        case 64U:  OP_WORD(HPU_INSN_PMAC_IMM64_P2_P0); break;
        case 192U: OP_WORD(HPU_INSN_PMAC_IMM192_P2_P0); break;
        case 255U: OP_WORD(HPU_INSN_PMAC_IMM255_P2_P0); break;
        default:   return failure(__LINE__, phase);
        }
        if (dstore_release(P2, LINE_OUT_B, EDGE_LINES) != 0)
            return failure(__LINE__, phase);
        if (run_and_wait() != 0) return failure(__LINE__, phase);

        for (unsigned i = 0U; i < EDGE_WORDS; ++i)
            expected[i] = ref_mul(vec_a[i], imm, q);
        if (v2_check_words("pmul-imm-edge", LINE_OUT, expected, EDGE_WORDS, q) != 0)
            return failure(__LINE__, phase);
        for (unsigned i = 0U; i < EDGE_WORDS; ++i)
            expected[i] = ref_add(vec_c[i], ref_mul(vec_a[i], imm, q), q);
        if (v2_check_words("pmac-imm-edge", LINE_OUT_B, expected, EDGE_WORDS, q) != 0)
            return failure(__LINE__, phase);
    }

    if (pfree(P0) != 0 || pfree(P1) != 0 || pfree(P4) != 0)
        return failure(__LINE__, phase);
    if (run_and_wait() != 0) return failure(__LINE__, phase);
    if (v2_check_memory("readonly-and-guard") != 0)
        return failure(__LINE__, phase);

    return case_pass(__FILE__);
}
