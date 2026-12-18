#ifndef HPU_CACHE_H
#define HPU_CACHE_H

#include <hpu/layout.h>
#include <stddef.h>

static inline void hpu_cache_clean(uintptr_t address, size_t bytes) {
    uintptr_t cursor = address & ~((uintptr_t)HPU_CACHE_BLOCK_BYTES - 1U);
    uintptr_t end = address + bytes;

    for (; cursor < end; cursor += HPU_CACHE_BLOCK_BYTES) {
        __asm__ volatile(".insn i 0x0f, 2, x0, %0, 2"
                         : : "r"(cursor) : "memory");
    }
    hpu_fence();
}

/*
 * 读回前统一使用 cbo.flush (imm12=2) 而非丢弃式 cbo.inval (imm12=0)：
 * HPU DMA 接在一致性 NoC 上，DSTORE CP=1 (AWCACHE=0xB) 会向共享 LLC 写分配脏行；
 * DMA 启动前数据准备已对窗口做过 cbo.flush，不会存在 CPU 旧脏行反冲覆盖风险，
 * 用 cbo.flush 可将 LLC 中的 DMA 新脏行刷回 DDR 并失效私有缓存。
 */
static inline void hpu_cache_invalidate(uintptr_t address, size_t bytes) {
    uintptr_t cursor = address & ~((uintptr_t)HPU_CACHE_BLOCK_BYTES - 1U);
    uintptr_t end = address + bytes;

    for (; cursor < end; cursor += HPU_CACHE_BLOCK_BYTES) {
        __asm__ volatile(".insn i 0x0f, 2, x0, %0, 2"
                         : : "r"(cursor) : "memory");
    }
    hpu_fence();
}

#endif
