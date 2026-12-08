"""HPU 64-object ISA v1.2 汇编/反汇编与 K=8 在线 Twiddle 打包/展开工具。

与 hpu-compiler (hpu-objects64-v1.2 / NTT ABI v4) 保持完全一致，不依赖 inline-asm。
"""
import re


CUSTOM0_OPCODE = 0x5B
CUSTOM1_OPCODE = 0x2B

AR3_OPCODES = {"padd": 0, "psub": 1, "pmul": 2, "pmac": 3}
STG_OPCODES = {"pntt": 4, "pintt": 5}
OPC_PMODLD = 6
OPC_PSYNC = 7
OPC_PFREE = 8

K_ARRAY_WIDTH = 128
K_BUTTERFLY_COUNT = 64
K_TWIDDLE_CHAINS = 8
K_STAGE_PARAM_WORDS = 128
K_MAX_DEGREE = 65536


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _parse_int(token, field_name):
    token = token.strip()
    try:
        return int(token, 0)
    except ValueError as exc:
        raise ValueError(f"invalid integer for {field_name}: {token}") from exc


def _parse_pobj(token, field_name):
    token = token.strip().lower()
    _require(re.fullmatch(r"p\d+", token) is not None, f"expected p<id> for {field_name}: {token}")
    val = int(token[1:])
    _require(0 <= val <= 63, f"{field_name} out of range 0..63: {val}")
    return val


def _parse_xreg(token, field_name):
    token = token.strip().lower()
    _require(re.fullmatch(r"x\d+", token) is not None, f"expected x<id> for {field_name}: {token}")
    val = int(token[1:])
    _require(0 <= val <= 31, f"{field_name} out of range 0..31: {val}")
    return val


def format_word_hex(word):
    _require(isinstance(word, int) and 0 <= word < (1 << 32), "HPU machine word out of 32-bit range")
    return f"0x{word:08X}"


def disassemble_v12_word(word):
    """严格解码 64-object v1.2 机器字为规范化汇编；非法编码或保留位非零直接拒绝。"""
    _require(isinstance(word, int) and 0 <= word < (1 << 32), "HPU machine word out of 32-bit range")
    opc = word & 0x7F
    if opc == CUSTOM1_OPCODE:
        obj = (word >> 26) & 63
        rs2 = (word >> 20) & 31
        rs1 = (word >> 15) & 31
        typ = (word >> 14) & 1
        cp = (word >> 13) & 1
        direction = (word >> 12) & 1
        flag = ((word >> 7) & 31) | (((word >> 25) & 1) << 5)
        if direction == 1:
            _require(flag == 0, f"DSTORE mask is reserved: 0x{word:08x}")
            return f"dstore x{rs1}, x{rs2}, p{obj}, {typ}, {cp}"
        if typ == 1:
            _require(flag in (0, 0x20), f"modulus table bank mask must be 0 or 32: 0x{word:08x}")
        return f"dload x{rs1}, x{rs2}, p{obj}, {typ}, {cp}, {flag}"
    if opc == CUSTOM0_OPCODE:
        op4 = (word >> 28) & 0xF
        if op4 in (0, 1, 2, 3):
            mnem = ("padd", "psub", "pmul", "pmac")[op4]
            pdst = (word >> 22) & 63
            psrc1 = (word >> 16) & 63
            imm_bit = (word >> 7) & 1
            if imm_bit:
                _require(op4 in (2, 3), f"only pmul/pmac support cimm8: 0x{word:08x}")
                imm8 = (word >> 8) & 0xFF
                return f"{mnem} p{pdst}, p{psrc1}, {imm8}"
            psrc2 = (word >> 8) & 63
            mode = (word >> 14) & 3
            _require(mode <= 1 and (mode == 0 or op4 == 2),
                     f"only object PMUL supports online mode 1: 0x{word:08x}")
            if mode:
                _require(psrc2 != psrc1 and psrc2 != pdst,
                         f"online PMUL parameters must differ from data/dst: 0x{word:08x}")
                return f"{mnem} p{pdst}, p{psrc1}, p{psrc2}, {mode}"
            return f"{mnem} p{pdst}, p{psrc1}, p{psrc2}"
        if op4 in (4, 5):
            mnem = "pntt" if op4 == 4 else "pintt"
            pdst = (word >> 22) & 63
            psrc1 = (word >> 16) & 63
            stage = (word >> 12) & 0xF
            mode = (word >> 10) & 3
            flag = (word >> 9) & 1
            _require(((word >> 7) & 3) == 0, f"NTT/INTT reserved bits must be zero: 0x{word:08x}")
            return f"{mnem} p{pdst}, p{psrc1}, {stage}, {mode}, {flag}"
        if op4 == OPC_PMODLD:
            _require((word & 0x0FFF00FF) == CUSTOM0_OPCODE, f"pmodld reserved bits must be zero: 0x{word:08x}")
            return f"pmodld {(word >> 8) & 0xFF}"
        if op4 == OPC_PSYNC:
            _require(word == 0x7000005B, f"psync reserved bits must be zero: 0x{word:08x}")
            return "psync"
        if op4 == OPC_PFREE:
            obj = (word >> 16) & 63
            _require((word & 0x0FC0FFFF) == CUSTOM0_OPCODE, f"pfree reserved bits must be zero: 0x{word:08x}")
            return f"pfree p{obj}"
    raise ValueError(f"unsupported HPU v1.2 machine word: 0x{word:08x}")


def disassemble_v12_words(words):
    return [disassemble_v12_word(word) for word in words]


def assemble_line(line):
    """严格汇编单条 64-object v1.2 指令，返回 (word, normalized_asm)。"""
    cleaned = line.split("#", 1)[0].split("//", 1)[0].strip()
    _require(bool(cleaned), "empty assembly line")
    parts = cleaned.split(None, 1)
    mnem = parts[0].lower()
    args = [arg.strip() for arg in parts[1].split(",")] if len(parts) == 2 else []

    if mnem in AR3_OPCODES:
        _require(len(args) in (3, 4), f"{mnem} expects 3 or 4 operands: {line}")
        op4 = AR3_OPCODES[mnem]
        pdst = _parse_pobj(args[0], "pdst")
        psrc1 = _parse_pobj(args[1], "psrc1")
        third = args[2].lower()
        if third.startswith("p"):
            psrc2 = _parse_pobj(third, "psrc2")
            mode = _parse_int(args[3], "mode") if len(args) == 4 else 0
            _require(0 <= mode <= 1, f"mode out of range: {mode}")
            _require(mode == 0 or mnem == "pmul", f"only object pmul supports mode 1: {line}")
            if mode == 1:
                _require(psrc2 != psrc1 and psrc2 != pdst,
                         f"online pmul parameter object must differ from data/dst: {line}")
            word = (op4 << 28) | (pdst << 22) | (psrc1 << 16) | (mode << 14) | (psrc2 << 8) | CUSTOM0_OPCODE
        else:
            _require(len(args) == 3, f"immediate {mnem} does not accept mode: {line}")
            _require(mnem in ("pmul", "pmac"), f"only pmul/pmac support cimm8: {line}")
            imm8 = _parse_int(third, "cimm8")
            _require(0 <= imm8 <= 0xFF, f"cimm8 out of range 0..255: {imm8}")
            word = (op4 << 28) | (pdst << 22) | (psrc1 << 16) | (imm8 << 8) | (1 << 7) | CUSTOM0_OPCODE
    elif mnem in STG_OPCODES:
        _require(len(args) == 5, f"{mnem} expects 5 operands: {line}")
        op4 = STG_OPCODES[mnem]
        pdst = _parse_pobj(args[0], "pdata")
        psrc1 = _parse_pobj(args[1], "pparam")
        stage = _parse_int(args[2], "stage")
        mode = _parse_int(args[3], "mode")
        flag = _parse_int(args[4], "flag")
        _require(0 <= stage <= 0xF and 0 <= mode <= 3 and 0 <= flag <= 1, f"invalid {mnem} fields: {line}")
        word = (op4 << 28) | (pdst << 22) | (psrc1 << 16) | (stage << 12) | (mode << 10) | (flag << 9) | CUSTOM0_OPCODE
    elif mnem == "pmodld":
        _require(len(args) == 1, f"pmodld expects 1 operand: {line}")
        mod_id = _parse_int(args[0], "mod_id")
        _require(0 <= mod_id <= 0xFF, f"mod_id out of range 0..255: {mod_id}")
        word = (OPC_PMODLD << 28) | (mod_id << 8) | CUSTOM0_OPCODE
    elif mnem == "pfree":
        _require(len(args) == 1, f"pfree expects 1 operand: {line}")
        obj = _parse_pobj(args[0], "obj_id")
        word = (OPC_PFREE << 28) | (obj << 16) | CUSTOM0_OPCODE
    elif mnem == "psync":
        _require(len(args) == 0, f"psync takes no operands: {line}")
        word = (OPC_PSYNC << 28) | CUSTOM0_OPCODE
    elif mnem in ("dload", "dstore"):
        is_store = mnem == "dstore"
        _require(len(args) == (5 if is_store else 6), f"{mnem} operand count mismatch: {line}")
        rs1 = _parse_xreg(args[0], "rs1")
        rs2 = _parse_xreg(args[1], "rs2")
        obj = _parse_pobj(args[2], "obj_id")
        typ = _parse_int(args[3], "rel" if is_store else "mod")
        cp = _parse_int(args[4], "cp")
        _require(typ in (0, 1) and cp in (0, 1), f"invalid {mnem} mod/rel/cp: {line}")
        flag = 0 if is_store else _parse_int(args[5], "bank_mask")
        _require(0 <= flag <= (0 if is_store else 63), f"bank_mask out of range: {flag}")
        if not is_store and typ == 1:
            _require(flag in (0, 0x20), f"modulus table bank mask must be 0 or 0x20: {flag}")
        word = (
            (obj << 26)
            | ((flag >> 5) << 25)
            | (rs2 << 20)
            | (rs1 << 15)
            | (typ << 14)
            | (cp << 13)
            | ((1 if is_store else 0) << 12)
            | ((flag & 0x1F) << 7)
            | CUSTOM1_OPCODE
        )
    else:
        raise ValueError(f"unknown HPU v1.2 mnemonic: {mnem}")

    normalized = disassemble_v12_word(word)
    return word, normalized


def assemble_source(text):
    result = []
    for raw in text.splitlines():
        cleaned = raw.split("#", 1)[0].split("//", 1)[0].strip()
        if not cleaned:
            continue
        result.append(assemble_line(cleaned))
    return result


def stage_parameter_ratio_count(degree, modulus):
    _require(K_ARRAY_WIDTH <= degree <= K_MAX_DEGREE and (degree & (degree - 1)) == 0 and modulus >= 3,
             "invalid stage twiddle parameter degree/modulus")
    count = 0
    batches = degree // K_ARRAY_WIDTH
    while batches > K_TWIDDLE_CHAINS:
        count += 1
        batches >>= 1
    return count


def expand_stage_twiddles(parameters, modulus, degree):
    ratio_count = stage_parameter_ratio_count(degree, modulus)
    _require(len(parameters) == K_STAGE_PARAM_WORDS and all(0 < v < modulus for v in parameters),
             "stage twiddle parameters require 128 canonical nonzero u32 words")
    batches = degree // K_ARRAY_WIDTH
    for slot in range(min(K_TWIDDLE_CHAINS, batches), K_TWIDDLE_CHAINS):
        _require(parameters[K_BUTTERFLY_COUNT + slot - 1] == 1, "unused stage twiddle V parameters must be 1")
    ratio_start = K_BUTTERFLY_COUNT + K_TWIDDLE_CHAINS - 1
    for idx in range(ratio_start + ratio_count, len(parameters)):
        _require(parameters[idx] == 1, "unused stage twiddle R/padding parameters must be 1")
    chains = []
    for slot in range(K_TWIDDLE_CHAINS):
        initial = 1 if slot == 0 else parameters[K_BUTTERFLY_COUNT + slot - 1]
        chains.append([(parameters[lane] * initial) % modulus for lane in range(K_BUTTERFLY_COUNT)])
    result = []
    for batch in range(batches):
        chain = chains[batch % K_TWIDDLE_CHAINS]
        result.extend(chain)
        if batch + K_TWIDDLE_CHAINS < batches:
            nxt = batch // K_TWIDDLE_CHAINS + 1
            ratio = 0
            while (nxt & 1) == 0:
                ratio += 1
                nxt >>= 1
            factor = parameters[ratio_start + ratio]
            chains[batch % K_TWIDDLE_CHAINS] = [(v * factor) % modulus for v in chain]
    return result


def pack_stage_twiddles(full_table, modulus, degree):
    ratio_count = stage_parameter_ratio_count(degree, modulus)
    _require(len(full_table) == degree // 2 and full_table[0] == 1 and all(0 < v < modulus for v in full_table),
             "stage twiddle table requires N/2 canonical nonzero roots and T[0]=1")
    parameters = [1] * K_STAGE_PARAM_WORDS
    parameters[:K_BUTTERFLY_COUNT] = full_table[:K_BUTTERFLY_COUNT]
    batches = degree // K_ARRAY_WIDTH
    for slot in range(1, min(K_TWIDDLE_CHAINS, batches)):
        parameters[K_BUTTERFLY_COUNT + slot - 1] = full_table[K_BUTTERFLY_COUNT * slot]
    ratio_start = K_BUTTERFLY_COUNT + K_TWIDDLE_CHAINS - 1
    for ratio in range(ratio_count):
        before = K_TWIDDLE_CHAINS * ((1 << ratio) - 1)
        after = K_TWIDDLE_CHAINS * (1 << ratio)
        inv = pow(full_table[K_BUTTERFLY_COUNT * before], -1, modulus)
        parameters[ratio_start + ratio] = (full_table[K_BUTTERFLY_COUNT * after] * inv) % modulus
    _require(expand_stage_twiddles(parameters, modulus, degree) == list(full_table),
             "stage twiddle table does not match K=8 physical recurrence")
    return parameters
