# HPU IT / ST 用例（1127 分支：去 `inline-asm` 版）

`1127` 分支已**彻底移除 `inline-asm` 子模块与旧 `03～07` 外部 C++ 生成器**，专注维护：
- **底层定向验证（`00～02` 组，41 项）**：使用自包含的 `hpu-objects64-v1.2` 编码器（[hpu_isa_v12.py](scripts/hpu_isa_v12.py)）与 K=8 NTT 物理布局模型（[hpu_ntt_layout.py](scripts/hpu_ntt_layout.py)）本地生成，无需任何外部子模块；
- **`hpu-compiler` 应用与 ST 交付（`06` 组，7 项）**：直接消费 `18241950925/hpu-compiler` 导出的 `hpu-application-package`（V1）与 `hpu-standalone-kernel` 交接包，固定记录在 [compiler_packages.json](compiler_packages.json)（schema v2），在 Python 接收器中完成全部机器字、DMA、只读区与 golden 校验，零 CMake 构建。

> 历史 `inline-asm` 对应的 `03～07` 回归仍完整保留在 `master` 分支。

## 当前分组

[cases.tsv](cases.tsv) 是唯一清单；默认交付单个 `hpu.zip`（只含 ELF 与 BIN）。

| 组 | 范围 | 默认数量 |
|---|---|---:|
| 00 | 冒烟、波形 hold、退出探针 | 11 |
| 01 | 配置、连接与数据通路（含 Q5/Q10 评审补强） | 10 |
| 02 | 边界与 RISC-V 交叉（含 Q2/Q3/Q4/Q7/Q8 评审补强） | 20 |
| 06 | `hpu-compiler` 应用与 ST 用例（`06_01`～`06_07`） | 7 |
| 合计 | 全部无 `inline-asm` 依赖 | 48 |

### 06 组 `hpu-compiler` 用例一览
- `06_01_ckks_chain_n8192`：`ckks-chain-v1`（CKKS multiply->relinearize->rescale，`N=8192, L=4->3`）
- `06_02_ckks_chain_n128`：`ckks-chain-n128`（CKKS 算子链，`N=128, L=4->3`）
- `06_03_ckks_chain_l3_n1024`：`ckks-chain-level3`（CKKS 算子链，`N=1024, L=3->2`）
- `06_04_bfv_modswitch_n8192`：`bfv-mod-switch-n8192`（BFV 两级 `mod_switch`，`N=8192, L=3->2/1`）
- `06_05_bfv_modswitch_prod_n128`：`bfv-mod-switch-product`（BFV 三分量乘积 `mod_switch`，`N=128, L=4->3`）
- `06_06_bgv_modswitch_n8192`：`bgv-mod-switch-n8192`（BGV 两级 `mod_switch`，`N=8192, L=3->2/1`）
- `06_07_bgv_modswitch_top_n128`：`bgv-mod-switch-top`（BGV 顶层 `mod_switch` 含 `original`/`alias`，`N=128, L=4->3`）

旧编号映射见 [case-id-migration.tsv](docs/case-id-migration.tsv)，评审差距与验证边界见 [VERIFICATION_REVIEW_GAPS.md](docs/VERIFICATION_REVIEW_GAPS.md)。

## 构建与接入新交接包

```bash
# 查看清单
make -C tests/hputest list

# 构建全部 48 项（ELF + BIN）
make -C tests/hputest all OUTPUT_ROOT=/disk/hpu/all

# 仅构建 06 组 hpu-compiler 应用与 ST 用例（零 CMake，秒级完成）
make -C tests/hputest st OUTPUT_ROOT=/disk/hpu/st

# 仅构建 00～02 底层定向用例
make -C tests/hputest lowlevel OUTPUT_ROOT=/disk/hpu/lowlevel

# 单项或静默构建（关闭 UART）
make -C tests/hputest one CASE_ID=06_01_ckks_chain_n8192 OUTPUT_ROOT=/disk/hpu/ckks
make -C tests/hputest silent OUTPUT_ROOT=/disk/hpu/silent

# 一键登记新的 hpu-compiler ST 交接包
python3 tests/hputest/scripts/sync_compiler_handoff.py \
  --archive external/hpu-compiler/<new-handoff>.tar.gz

# 契约单测与源码审计
make -C tests/hputest test
make -C tests/hputest audit
```

## 验证边界
`make test` 运行主机契约单测，`make audit` 核对独立入口、连续编号、语义去重与源码引用。
构建、软件模型、机器字反汇编与嵌入镜像检查通过均为 `BUILD_READY_NOT_IT_PASS`（`hardware_verified: false`），**不代表 RTL 仿真或 FPGA 硬件通过**。`00_01` 故意无限保持，`00_11` 故意返回 1，不能要求所有 ELF 返回 0。
