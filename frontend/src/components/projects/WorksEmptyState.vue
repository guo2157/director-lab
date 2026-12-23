<script setup lang="ts">
/**
 * 作品首页空状态：还没有任何作品（单集与连续集都没有）时的首屏。
 *
 * 版式（2026-12-17 五改，按用户指定）：
 * 沿用「左文右卡」两栏构图（左：标题 + 说明 + 唯一品牌填充主 CTA；右：音乐与视频
 * 创作入口卡）。顶部留白收紧：内容贴近页面上部排布，不再做大幅光学居中，
 * 避免首屏上方大片死黑。
 */
import { NIcon } from 'naive-ui'
import {
  ArrowForwardOutline,
  FilmOutline,
  MicOutline,
  MusicalNotesOutline,
  VideocamOutline,
} from '@vicons/ionicons5'
import { useRouter } from 'vue-router'
import KtvMicIcon from '@/components/KtvMicIcon.vue'

const emit = defineEmits<{ create: [] }>()
const router = useRouter()
</script>

<template>
  <section class="works-empty" aria-labelledby="works-empty-title">
    <div class="empty-stage">
      <!-- 左：标题 + 说明 + 主 CTA（原四格胶片条已按要求移除） -->
      <div class="empty-copy">
        <h2 id="works-empty-title" class="empty-title">还没有作品</h2>
        <p class="empty-desc">新建一个作品，从剧本、分镜到成片走一遍完整流程。</p>

        <button type="button" class="primary-cta btn-brand" @click="emit('create')">
          <n-icon :component="FilmOutline" :size="18" aria-hidden="true" />
          <span>短剧创作</span>
        </button>
      </div>

      <!-- 右：其他创作工具（次级入口卡） -->
      <div class="side-entries" role="group" aria-label="其他创作工具">
        <button type="button" class="entry entry--music" @click="router.push('/music')">
          <span class="entry-icon" aria-hidden="true">
            <n-icon :component="MusicalNotesOutline" :size="18" />
          </span>
          <span class="entry-body">
            <span class="entry-name">音乐创作</span>
            <span class="entry-desc">写歌词、配风格，直接出一首歌</span>
          </span>
          <n-icon class="entry-arrow" :component="ArrowForwardOutline" :size="15" aria-hidden="true" />
        </button>

        <button type="button" class="entry entry--mv" @click="router.push('/mv')">
          <span class="entry-icon" aria-hidden="true">
            <n-icon :component="VideocamOutline" :size="18" />
          </span>
          <span class="entry-body">
            <span class="entry-name">MV 视频</span>
            <span class="entry-desc">音频配画面，逐段生成再拼成片</span>
          </span>
          <n-icon class="entry-arrow" :component="ArrowForwardOutline" :size="15" aria-hidden="true" />
        </button>

        <button
          type="button"
          class="entry entry--digital"
          @click="router.push('/digital')"
        >
          <span class="entry-icon" aria-hidden="true">
            <n-icon :component="MicOutline" :size="18" />
          </span>
          <span class="entry-body">
            <span class="entry-name">口播创作</span>
            <span class="entry-desc">口播文案配人物形象，生成数字人视频</span>
          </span>
          <n-icon class="entry-arrow" :component="ArrowForwardOutline" :size="15" aria-hidden="true" />
        </button>

        <button
          type="button"
          class="entry entry--sing"
          @click="router.push('/sing')"
        >
          <span class="entry-icon" aria-hidden="true">
            <n-icon :component="KtvMicIcon" :size="18" />
          </span>
          <span class="entry-body">
            <span class="entry-name">唱歌创作</span>
            <span class="entry-desc">歌曲配人物形象，生成唱歌视频</span>
          </span>
          <n-icon class="entry-arrow" :component="ArrowForwardOutline" :size="15" aria-hidden="true" />
        </button>
      </div>
    </div>
  </section>
</template>

<style scoped>
/* 顶部留白收紧（40px 起、上限 120px）：1440×900 下 12vh=108px，
   叠加 .page 顶部内边距后内容落在首屏上部，上方不再留大片空白。 */
.works-empty {
  padding-top: clamp(var(--sp-10), 12vh, 120px);
}

.empty-stage {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(280px, 340px);
  align-items: start;
  gap: var(--sp-8);
  width: 100%;
  max-width: 1000px;
  /* 内容块在 .page（1440）内水平居中，宽屏下左右留白对称，
     不再整体贴左把空白全甩到右侧 */
  margin: 0 auto;
}

.empty-copy {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  min-width: 0;
  /* 左栏内容在网格列内居中，不贴页面左缘，整体视觉重心右移 */
  justify-self: center;
}

.empty-title {
  margin: 0;
  font-family: var(--font-display);
  font-size: 30px;
  font-weight: 700;
  line-height: 1.2;
  letter-spacing: -0.022em;
  color: var(--text-primary);
}
.empty-desc {
  margin: var(--sp-2) 0 0;
  /* 中文按 em 计宽：24 字 ≈ 24em，30em 保证桌面端一行说完不折行 */
  max-width: 30em;
  font-size: 14px;
  line-height: 1.6;
  color: var(--text-secondary);
}

/* 主 CTA：页面唯一品牌填充按钮 */
.primary-cta {
  display: inline-flex;
  align-items: center;
  gap: var(--sp-2);
  height: 44px;
  margin-top: var(--sp-6);
  padding: 0 var(--sp-6);
  font-family: var(--font-display);
  font-size: 16px;
  letter-spacing: 0.01em;
  border-radius: var(--radius);
  cursor: pointer;
}
.primary-cta :deep(.n-icon) {
  flex: none;
}

/* ---------- 次级入口：音乐与视频创作工具 ---------- */
.side-entries {
  display: flex;
  flex-direction: column;
  gap: var(--sp-3);
  min-width: 0;
  padding-left: var(--sp-6);
  border-left: 1px solid var(--border-subtle);
}
.entry {
  display: flex;
  align-items: center;
  gap: var(--sp-3);
  width: 100%;
  padding: var(--sp-3) var(--sp-4);
  font: inherit;
  text-align: left;
  color: var(--text-primary);
  background: var(--bg-panel);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-lg);
  box-shadow: var(--card-sheen);
  cursor: pointer;
  transition:
    background-color var(--transition-fast),
    border-color var(--transition-fast),
    box-shadow var(--transition-fast);
}
/* 主题色只在局部变量注入，所有入口共用同一套结构与状态规则 */
.entry--music {
  --entry-primary: var(--entry-music-primary);
  --entry-line: var(--entry-music-line);
  --entry-glow: var(--entry-music-glow);
  --entry-surface-hover: var(--entry-music-surface-hover);
}
.entry--mv,
.entry--digital,
.entry--sing {
  --entry-primary: var(--entry-mv-primary);
  --entry-line: var(--entry-mv-line);
  --entry-glow: var(--entry-mv-glow);
  --entry-surface-hover: var(--entry-mv-surface-hover);
}
.entry:hover,
.entry:focus-visible {
  background: var(--entry-surface-hover);
  border-color: var(--entry-line);
  box-shadow: var(--card-sheen), 0 0 14px var(--entry-glow);
}
.entry-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: none;
  width: 36px;
  height: 36px;
  border: 1px solid var(--entry-line);
  border-radius: var(--radius);
  color: var(--entry-primary);
  background: var(--bg-sunken);
}
.entry-body {
  display: flex;
  flex: 1;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}
.entry-name {
  font-family: var(--font-display);
  font-size: 15px;
  font-weight: 600;
  line-height: 1.3;
  letter-spacing: -0.004em;
  color: var(--text-primary);
}
.entry-desc {
  font-size: 12.5px;
  line-height: 1.45;
  color: var(--text-tertiary);
}
.entry-arrow {
  flex: none;
  color: var(--text-tertiary);
  transition:
    color var(--transition-fast),
    transform var(--transition-fast);
}
.entry:hover .entry-arrow,
.entry:focus-visible .entry-arrow {
  color: var(--entry-primary);
  transform: translateX(3px);
}

/* ---------- 响应式（只允许 1100 / 768 / 480 三档） ---------- */
@media (max-width: 1100px) {
  .empty-stage {
    gap: var(--sp-6);
  }
}

@media (max-width: 768px) {
  .works-empty {
    padding-top: var(--sp-8);
  }
  .empty-stage {
    grid-template-columns: minmax(0, 1fr);
    gap: var(--sp-6);
  }
  .side-entries {
    padding-left: 0;
    padding-top: var(--sp-5);
    border-left: 0;
    border-top: 1px solid var(--border-subtle);
  }
}

@media (max-width: 480px) {
  .empty-title {
    font-size: 24px;
  }
  .primary-cta {
    width: 100%;
    justify-content: center;
  }
  .entry {
    padding: var(--sp-3);
  }
  .entry-icon {
    width: 32px;
    height: 32px;
  }
}
</style>
