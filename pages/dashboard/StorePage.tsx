import { StoreCardBuilder, loadCard, validCard } from '../../components/StoreCardBuilder';
import React, { useState, useEffect, useRef } from 'react';
import { AppConfig, VideoProvider } from '../../types';
import { Plus, Trash2, DollarSign, Play, Square, Loader2, Lock, Sparkles, Layers, Radio, Clock, Smartphone, ExternalLink } from 'lucide-react';
import { useNavigate } from 'react-router-dom';
import { apiService } from '../../services/apiService';
import { processSinglePost } from '../../services/postProcessor';
import { addActionLog } from '../../services/actionHistory';
import { ActionHistoryPanel } from '../../components/ActionHistoryPanel';
import { IntervalSelector } from '../../components/IntervalSelector';
import { ProductParserSettings } from '../../components/ProductParserSettings';
import { taskExecutionService, ActiveTaskState } from '../../services/taskExecutionService';
import { loadUserSavedConfig, saveUserSavedConfig } from '../../services/userConfig';
import { MiniAppShowcaseModal } from '../../components/MiniAppShowcaseModal';

interface StorePageProps {
  config: AppConfig;
  setConfig: (c: AppConfig) => void;
}

export const StorePage: React.FC<StorePageProps> = ({ config }) => {
  const navigate = useNavigate();
  const isAuth = config.telegramAuth.step === 'AUTHENTICATED';

  // Saved user config from localStorage
  const [savedCfg] = useState(loadUserSavedConfig);

  // Global persistent state from taskExecutionService
  const [taskState, setTaskState] = useState<ActiveTaskState>(taskExecutionService.getStoreState());

  // Multi-donor and Multi-Target channels (up to 3 destination channels simultaneously)
  const [donors, setDonors] = useState<string[]>(savedCfg.storeDonors.length ? savedCfg.storeDonors : ['@somoniyon1998']);
  const [newDonor, setNewDonor] = useState('');
  
  const [targetChannels, setTargetChannels] = useState<string[]>(savedCfg.storeTargets.length ? savedCfg.storeTargets : ['@my_store']);
  const [newTarget, setNewTarget] = useState('');

  // AI Prompt for Store
  const [promptRules, setPromptRules] = useState(savedCfg.storePrompt);
  const [enableProductModel, setEnableProductModel] = useState(false);
  const [startingProductModel, setStartingProductModel] = useState(false);

  // Pricing markups
  const [priceMode, setPriceMode] = useState<'single' | 'opt_retail' | 'three_tier'>(savedCfg.priceMode || 'single');
  const [singleMarkupPct, setSingleMarkupPct] = useState(savedCfg.singleMarkupPct !== undefined ? savedCfg.singleMarkupPct : 30);
  const [wholesalePct, setWholesalePct] = useState(savedCfg.wholesalePct !== undefined ? savedCfg.wholesalePct : 10);
  const [dropPct, setDropPct] = useState(savedCfg.dropPct !== undefined ? savedCfg.dropPct : 20);
  const [retailPct, setRetailPct] = useState(savedCfg.retailPct !== undefined ? savedCfg.retailPct : 30);
  const [card, setCard] = useState(loadCard);
  const [currency] = useState(config.pricing.currencySymbol || '₽');

  // Batch & Interval settings
  const [copyCount, setCopyCount] = useState<number>(savedCfg.copyCount || 100);
  const [intervalMinutes, setIntervalMinutes] = useState<number>(savedCfg.intervalMinutes || 15);
  
  // HYBRID MODE: Enable Live Monitoring after Batch Copy
  const [enableLiveMonitoringAfterBatch, setEnableLiveMonitoringAfterBatch] = useState<boolean>(true);

  // 👗 Virtual Try-On (VTON) на фирменную модель
  const [enableVton, setEnableVton] = useState<boolean>(savedCfg.enableVton || false);
  const [brandBadgeText, setBrandBadgeText] = useState<string>(savedCfg.brandBadgeText || 'НАШ МАГАЗИН');
  const [watermarkPosition, setWatermarkPosition] = useState<string>(savedCfg.watermarkPosition || 'auto');
  const [testingVton, setTestingVton] = useState<boolean>(false);
  const [vtonResultImg, setVtonResultImg] = useState<string | null>(null);
  const [vtonSourceImg, setVtonSourceImg] = useState<string | null>(null);
  const [vtonError, setVtonError] = useState<string | null>(null);

  const handleTestVton = async () => {
    setTestingVton(true);
    setVtonError(null);
    try {
      const activeDonor = (donors && donors.length > 0 ? donors[0] : newDonor || '').trim();
      const res = await apiService.cleanWatermarkPreview(
        'latest',
        brandBadgeText.trim(),
        activeDonor || undefined,
        brandBadgeText.trim() ? 'hybrid' : 'clean',
        watermarkPosition || 'auto'
      );
      if (res && res.preview_url) {
        setVtonResultImg(res.preview_url);
        if (res.garment_url) setVtonSourceImg(res.garment_url);
      } else {
        setVtonError('Не удалось выполнить очистку фото.');
      }
    } catch (err: any) {
      setVtonError(err?.message || 'Ошибка сервера при очистке фото');
    } finally {
      setTestingVton(false);
    }
  };

  // VIP AI Video Generation
  const [enableVideoGen, setEnableVideoGen] = useState<boolean>(savedCfg.enableVideoGen || false);
  const [videoAspectRatio, setVideoAspectRatio] = useState<'9:16' | '1:1'>(savedCfg.videoAspectRatio || '9:16');
  const [videoProvider, setVideoProvider] = useState<VideoProvider>(savedCfg.videoProvider || 'builtin');
  const [videoApiKey]     = useState<string>(savedCfg.videoApiKey || '');
  const [videoMotionStyle] = useState<'trending_cinematic' | 'studio_rotation' | 'lifestyle_motion' | 'fast_reels'>(savedCfg.videoMotionStyle || 'trending_cinematic');

  // Toggles
  const [filterAds, setFilterAds] = useState(true);
  const [downloadPhotos, setDownloadPhotos] = useState(true);
  const [syncToMiniApp, setSyncToMiniApp] = useState(true);
  const [createArticles, setCreateArticles] = useState(true);
  const [articlePrefix, setArticlePrefix] = useState(savedCfg.articlePrefix || 'ART');
  const [isMiniAppModalOpen, setIsMiniAppModalOpen] = useState(false);


  // Cancel ref for instant loop termination
  const cancelRef = useRef(false);

  // Subscribe to task execution service updates so state persists across tab switches
  useEffect(() => {
    const unsubscribe = taskExecutionService.subscribe(() => {
      setTaskState(taskExecutionService.getStoreState());
    });
    return unsubscribe;
  }, []);

  const cleanChannel = (input: string): string => {
    let s = input.trim();
    if (s.startsWith('@http://') || s.startsWith('@https://') || s.startsWith('@t.me/')) s = s.slice(1);
    if (s.includes('t.me/')) {
      const parts = s.split('t.me/').pop()?.split('/')[0].split('?')[0];
      if (parts && !parts.startsWith('+') && !parts.startsWith('joinchat/')) return `@${parts}`;
      return s;
    }
    if (!s.startsWith('@') && !s.startsWith('-')) return `@${s}`;
    return s;
  };

  const addDonor = () => {
    if (!newDonor.trim()) return;
    const clean = cleanChannel(newDonor);
    if (!donors.includes(clean)) {
      const updated = [...donors, clean];
      setDonors(updated);
      taskExecutionService.updateStoreState({ donors: updated });
      saveUserSavedConfig({ storeDonors: updated });
    }
    setNewDonor('');
  };

  const removeDonor = (idx: number) => {
    const updated = donors.filter((_, i) => i !== idx);
    setDonors(updated);
    taskExecutionService.updateStoreState({ donors: updated });
    saveUserSavedConfig({ storeDonors: updated });
  };

  const addTargetChannel = () => {
    if (!newTarget.trim()) return;
    if (targetChannels.length >= 3) {
      alert('Можно вести максимум 3 целевых канала одновременно');
      return;
    }
    const clean = cleanChannel(newTarget);
    if (!targetChannels.includes(clean)) {
      const updated = [...targetChannels, clean];
      setTargetChannels(updated);
      taskExecutionService.updateStoreState({ targets: updated });
      saveUserSavedConfig({ storeTargets: updated });
    }
    setNewTarget('');
  };

  const removeTargetChannel = (idx: number) => {
    if (targetChannels.length <= 1) {
      alert('Укажите хотя бы один целевой канал');
      return;
    }
    const updated = targetChannels.filter((_, i) => i !== idx);
    setTargetChannels(updated);
    taskExecutionService.updateStoreState({ targets: updated });
    saveUserSavedConfig({ storeTargets: updated });
  };

  // МГНОВЕННАЯ ОСТАНОВКА ИМПОРТА
  const stopImport = () => {
    cancelRef.current = true;
    taskExecutionService.stopStore();
    addActionLog('⏹ Остановка', 'Парсинг магазина остановлен пользователем', 'stopped');
  };

  const formatCountdown = (totalSec: number): string => {
    const h = Math.floor(totalSec / 3600);
    const m = Math.floor((totalSec % 3600) / 60);
    const s = totalSec % 60;
    if (h > 0) {
      return `${h} ч ${m.toString().padStart(2, '0')} мин ${s.toString().padStart(2, '0')} сек`;
    }
    return `${m.toString().padStart(2, '0')}:${s.toString().padStart(2, '0')}`;
  };

  const pricing = { price_mode: priceMode, single_markup: singleMarkupPct, wholesale_markup: wholesalePct,
    drop_markup: dropPct, retail_markup: retailPct, currency };
  const handleStartStore = async () => {
    if (!validCard(card)) { alert('Проверьте пороги розничной наценки'); return; }
    if (!isAuth && !config.isSimulationMode) {
      alert('Подключите Telegram аккаунт!');
      navigate('/login');
      return;
    }

    if (donors.length === 0) {
      alert('Укажите хотя бы один магазин-донор');
      return;
    }

    if (targetChannels.length === 0) {
      alert('Укажите хотя бы один целевой канал для публикации');
      return;
    }

    if (enableProductModel) {
      setStartingProductModel(true);
      try {
        await apiService.startProductParser({request_id: crypto.randomUUID(), module: 'store', donors: donors.map(cleanChannel), targets: targetChannels.map(cleanChannel), limit: copyCount, interval_seconds: Math.round(intervalMinutes * 60), prompt: promptRules, create_articles: createArticles, sync_to_miniapp: syncToMiniApp, article_prefix: articlePrefix, filter_ads: filterAds, ...pricing, card, live_monitoring: enableLiveMonitoringAfterBatch});
        taskExecutionService.followServerTask('store', donors.map(cleanChannel), targetChannels.map(cleanChannel), copyCount);
      } catch (exc) { alert(exc instanceof Error ? exc.message : 'Не удалось запустить фоновый парсинг.'); }
      finally { setStartingProductModel(false); }
      return;
    }
    cancelRef.current = false;
    const donorClean = cleanChannel(donors[0]);
    const targetCleanList = targetChannels.map(cleanChannel);

    try {
      await taskExecutionService.startAutonomousServerTask({
        module: 'store',
        donor: donorClean,
        donors: donors.map(cleanChannel),
        targets: targetCleanList,
        limit: copyCount,
        total: copyCount,
        interval_seconds: Math.round(intervalMinutes * 60),
        prompt: promptRules,
        filter_ads: filterAds,
        download_photos: downloadPhotos,
        create_articles: createArticles,
        sync_to_miniapp: syncToMiniApp,
        article_prefix: articlePrefix || 'ART',
        live_monitoring: enableLiveMonitoringAfterBatch,
        ...pricing, card,
        vton_enabled: enableVton,
        brand_badge_text: brandBadgeText || undefined,
        watermark_position: watermarkPosition || 'auto',
        enable_video_gen: enableVideoGen,
        video_aspect_ratio: videoAspectRatio,
        video_provider: videoProvider,
        video_api_key: videoApiKey || undefined,
        video_motion_style: videoMotionStyle,
      });
      addActionLog('🛒 Автономный запуск магазина (Сервер)', `Запущен фоновый перенос ${copyCount} товаров из ${donorClean} ➔ ${targetCleanList.join(', ')}. Можно закрывать сайт!`, 'success');
      return;
    } catch (exc) {
      alert(exc instanceof Error ? exc.message : 'Не удалось запустить фоновый перенос на сервере.');
      return;
    }

    try {
      // 1. Fetch N messages from donor channel
      const messages = await apiService.fetchHistory(donorClean, copyCount);
      if (cancelRef.current || taskExecutionService.isStoreCancelled()) return;

      if (!messages || messages.length === 0) {
        taskExecutionService.updateStoreState({
          isProcessing: false,
          statusMessage: `Канал ${donorClean} пуст или не удалось прочитать посты.`
        });
        return;
      }

      taskExecutionService.updateStoreState({
        total: messages.length,
        statusMessage: `Найдено ${messages.length} товаров. Публикация в каналы: ${targetCleanList.join(', ')}...`
      });

      // 2. Sequential processing and publishing to ALL target channels
      for (let i = 0; i < messages.length; i++) {
        if (cancelRef.current || taskExecutionService.isStoreCancelled()) break;

        const msg = messages[i];

        // Skip ads filter option
        if (filterAds && (msg.text.toLowerCase().includes('реклама') || msg.text.toLowerCase().includes('подпишись'))) {
          const currentLogs = taskExecutionService.getStoreState().logs;
          taskExecutionService.updateStoreState({
            logs: [{ title: `Товар #${i + 1}`, text: msg.text, status: 'skipped_ad' }, ...currentLogs]
          });
          continue;
        }

        taskExecutionService.updateStoreState({
          current: i + 1,
          countdownSec: 0,
          statusMessage: `Импорт товара ${i + 1} из ${messages.length} — AI рерайт и расчет цен...`
        });

        if (cancelRef.current || taskExecutionService.isStoreCancelled()) break;

        // AI rewrite & price calculation
        const result = await processSinglePost(msg.text, {
          ...config,
          useAI: true,
          removeLinks: true,
          useOriginalOnError: true,
          pricing: {
            mode: priceMode,
            singleMarkupPercent: singleMarkupPct,
            wholesalePercent: wholesalePct,
            dropPercent: dropPct,
            retailPercent: retailPct,
            currencySymbol: currency
          }
        }, false, undefined, true);

        if (cancelRef.current || taskExecutionService.isStoreCancelled()) break;

        // ── ШАГ 1: Получаем конфиг бота (username для ссылки) ─────
        let botUsername = '';
        try {
          const botCfgRes = await fetch('/api/orderbot/config');
          if (botCfgRes.ok) {
            const botData = await botCfgRes.json();
            if (botData.config?.bot_username) {
              botUsername = botData.config.bot_username.replace('@', '');
            }
          }
        } catch (_) {}

        if (cancelRef.current || taskExecutionService.isStoreCancelled()) break;

        // ── ШАГ 2: Создаём артикул ЗАРАНЕЕ (до отправки поста) ────
        let articleCode = '';
        if (createArticles) {
          try {
            const articleRes = await fetch('/api/articles', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({
                title: result.processedContent.split('\n')[0]?.slice(0, 120) || `Товар #${i + 1}`,
                description: result.processedContent,
                original_text: msg.text,
                price: result.calculatedPrice ? `${result.calculatedPrice} ${currency}` : undefined,
                wholesale_price: result.wholesalePrice ? `${result.wholesalePrice} ${currency}` : undefined,
                drop_price: result.dropPrice ? `${result.dropPrice} ${currency}` : undefined,
                currency,
                source_channel: donorClean,
                target_channel: targetCleanList[0],
                category: 'Товар',
                article_prefix: articlePrefix || 'ART',
                source_msg_id: msg.id   // ← ID поста донора для загрузки фото ботом
              })
            });

            if (articleRes.ok) {
              const artData = await articleRes.json();
              articleCode = artData.article_code || '';
            }
          } catch (err) {
            console.error('Article creation error:', err);
          }
        }

        if (cancelRef.current || taskExecutionService.isStoreCancelled()) break;

        // ── ШАГ 3: Дописываем артикул и скрытую кнопку-ссылку в текст поста ──────
        if (articleCode) {
          result.processedContent += `\n\n🏷️ **Артикул:** \`${articleCode}\``;
          if (botUsername) {
            result.processedContent += `\n👉 [🛒 Чтобы заказать — нажмите сюда](https://t.me/${botUsername}?start=${articleCode})`;
          }
          taskExecutionService.updateStoreState({
            statusMessage: `Товар ${i + 1}: артикул ${articleCode} присвоен, отправляю в канал...`
          });
        }

        if (cancelRef.current || taskExecutionService.isStoreCancelled()) break;

        // ── ШАГ 4: ОТПРАВКА ВО ВСЕ ЦЕЛЕВЫЕ КАНАЛЫ ────────────────
        let lastMediaCount = 0;
        let isSkipped = false;

        for (const target of targetCleanList) {
          if (cancelRef.current || taskExecutionService.isStoreCancelled()) break;
          taskExecutionService.updateStoreState({
            statusMessage: `Публикация товара ${i + 1} в канал ${target}...`
          });

          const sendRes: any = await apiService.sendPost(
            target,
            result.processedContent,
            donorClean,
            msg.id,
            downloadPhotos,
            articleCode || undefined,
            botUsername || undefined,
            enableVideoGen,
            videoAspectRatio,
            result.calculatedPrice ? `${result.calculatedPrice} ${currency}` : undefined,
            videoProvider,
            videoApiKey || undefined,
            videoMotionStyle,
            true,
            enableVton,
            brandBadgeText || undefined,
            watermarkPosition || 'auto'
          );
          
          if (sendRes && sendRes.status === 'skipped') {
            isSkipped = true;
            var skipDetail = sendRes.detail || 'Пропущен (дубликат)';
          } else if (sendRes) {
            lastMediaCount = sendRes.media_count || (sendRes.has_media ? 1 : 0);
          }
        }

        if (cancelRef.current || taskExecutionService.isStoreCancelled()) break;

        const currentLogs = taskExecutionService.getStoreState().logs;

        if (isSkipped) {
          taskExecutionService.updateStoreState({
            logs: [
              {
                id: msg.id,
                title: `Товар #${i + 1}`,
                text: msg.text,
                status: 'skipped_duplicate',
                detail: skipDetail || 'Пропущен (дубликат 24ч)',
                time: new Date().toLocaleTimeString()
              },
              ...currentLogs
            ]
          });
          addActionLog('🛡️ Пропущен дубликат', `Товар #${i + 1}: ${skipDetail}`, 'warning');
          continue;
        }

        // ── ШАГ 5: Синхронизация с Mini App (после успешной публикации) ──
        if (syncToMiniApp) {
          fetch('/api/miniapp/publish', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              title: result.processedContent.split('\n')[0] || `Товар #${i + 1}`,
              text: result.processedContent,
              price: result.calculatedPrice ? `${result.calculatedPrice} ${currency}` : undefined,
              source_channel: donorClean,
              target_channel: targetCleanList[0],
              category: 'Store'
            })
          }).catch(err => console.error('MiniApp sync error:', err));
        }

        taskExecutionService.updateStoreState({
          logs: [
            {
              id: msg.id,
              title: `Товар #${i + 1}`,
              original: msg.text,
              processed: result.processedContent,
              prices: result.calculatedPrices,
              mediaCount: lastMediaCount,
              status: 'published',
              time: new Date().toLocaleTimeString()
            },
            ...currentLogs
          ]
        });
        addActionLog('✅ Опубликовано', `Товар #${i + 1} выложен в ${targetCleanList.join(', ')}`, 'success');

        // Interval delay countdown (with instant abort check!)
        if (intervalMinutes > 0 && i < messages.length - 1) {
          const totalWaitSec = intervalMinutes * 60;
          for (let sec = totalWaitSec; sec > 0; sec--) {
            if (cancelRef.current || taskExecutionService.isStoreCancelled()) break;
            taskExecutionService.updateStoreState({
              current: i + 1,
              countdownSec: sec,
              statusMessage: `Опубликовано ${i + 1}/${messages.length}. Пауза до следующего товара: ${formatCountdown(sec)}`
            });
            await new Promise(r => setTimeout(r, 1000));
          }
        }
        if (cancelRef.current || taskExecutionService.isStoreCancelled()) break;
      }

      // 3. HYBRID TRANSITION TO LIVE MONITORING
      if (!cancelRef.current && !taskExecutionService.isStoreCancelled() && enableLiveMonitoringAfterBatch) {
        try {
          const proj = await apiService.createProject({
            name: `Магазин: ${donorClean} ➔ ${targetCleanList.join(', ')}`,
            donor_channel_id: donorClean,
            target_channel_id: targetCleanList.join(', '),
            rewrite_enabled: true,
            rewrite_prompt: 'Стильное продающее описание товара',
            remove_links: true,
            vton_enabled: enableVton,
            check_interval: intervalMinutes * 60,
          });
          if (proj && proj.id) {
            await apiService.startProject(proj.id);
          }
        } catch (projErr) {
          console.warn('Failed to register backend project for store:', projErr);
        }
        taskExecutionService.updateStoreState({
          isLiveMonitoring: true,
          countdownSec: 0,
          statusMessage: `✅ Пакетный импорт ${messages.length} товаров завершён! Включён ЖИВОЙ АВТО-МОНИТОРИНГ для ${targetCleanList.length} каналов...`
        });
        addActionLog('🔴 Живой мониторинг', `Система отслеживает новые посты в ${donorClean}`, 'success');
      } else if (!cancelRef.current && !taskExecutionService.isStoreCancelled()) {
        taskExecutionService.updateStoreState({
          isProcessing: false,
          countdownSec: 0,
          statusMessage: `🎉 Все ${messages.length} товаров успешно выложены в ${targetCleanList.join(', ')}!`
        });
        addActionLog('🎉 Завершено', `Перенос ${messages.length} товаров завершён`, 'success');
      }
    } catch (e: any) {
      if (!cancelRef.current && !taskExecutionService.isStoreCancelled()) {
        taskExecutionService.updateStoreState({
          isProcessing: false,
          statusMessage: `Ошибка переноса: ${e.message}`
        });
        addActionLog('❌ Ошибка', e.message, 'error');
      }
    } finally {
      if (!enableLiveMonitoringAfterBatch || cancelRef.current || taskExecutionService.isStoreCancelled()) {
        taskExecutionService.updateStoreState({ isProcessing: false, countdownSec: 0 });
      }
    }
  };

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 24 }}>
      {/* Header */}
      <div style={{
        background: 'linear-gradient(135deg, rgba(244,166,35,0.12), rgba(15,15,15,0.95))',
        border: '1px solid rgba(244,166,35,0.25)',
        borderRadius: 24, padding: 32
      }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 14, marginBottom: 12 }}>
          <div style={{ width: 48, height: 48, borderRadius: 16, background: 'rgba(244,166,35,0.2)', display: 'flex', alignItems: 'center', justifyContent: 'center', fontSize: 26 }}>
            🛒
          </div>
          <div>
            <h2 style={{ fontFamily: "'Space Grotesk', sans-serif", fontSize: 24, fontWeight: 800, color: '#fff' }}>
              Раздел: Парсер интернет-магазинов (Мульти-канальный режим)
            </h2>
            <p style={{ color: 'rgba(255,255,255,0.5)', fontSize: 14, marginTop: 2 }}>
              Ведение до 3-х целевых каналов одновременно по одному API ID. Перенос N постов с интервалом и переход в авто-мониторинг.
            </p>
          </div>
        </div>
      </div>

      {!isAuth && (
        <div style={{
          background: 'rgba(244,166,35,0.1)', border: '1px solid rgba(244,166,35,0.3)',
          borderRadius: 16, padding: 16, display: 'flex', alignItems: 'center', gap: 12, color: '#f4a623', fontSize: 14
        }}>
          <Lock size={18} />
          <span>Для автопубликации товаров подключите Telegram аккаунт.</span>
          <button onClick={() => navigate('/login')} style={{ marginLeft: 'auto', background: '#f4a623', color: '#000', fontWeight: 700, padding: '6px 14px', borderRadius: 8, border: 'none', cursor: 'pointer' }}>
            Войти
          </button>
        </div>
      )}

      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(290px, 1fr))', gap: 20 }}>
        {/* Left Column */}
        <div style={{ display: 'flex', flexDirection: 'column', gap: 20 }}>
          {/* Donors */}
          <div style={{ background: 'rgba(255,255,255,0.03)', border: '1px solid rgba(255,255,255,0.08)', borderRadius: 20, padding: 24 }}>
            <h3 style={{ fontSize: 16, fontWeight: 700, color: '#fff', marginBottom: 16 }}>
              🛍️ Магазин-донор (откуда копировать)
            </h3>
            <div style={{ display: 'flex', gap: 8, marginBottom: 16 }}>
              <input
                type="text"
                value={newDonor}
                onChange={e => setNewDonor(e.target.value)}
                placeholder="@somoniyon1998 или ссылка"
                onKeyDown={e => e.key === 'Enter' && addDonor()}
                style={{ flex: 1, background: 'rgba(0,0,0,0.4)', border: '1px solid rgba(255,255,255,0.1)', borderRadius: 12, padding: '10px 14px', color: '#fff', fontSize: 14, outline: 'none' }}
              />
              <button onClick={addDonor} style={{ background: 'rgba(244,166,35,0.2)', border: '1px solid rgba(244,166,35,0.4)', color: '#f4a623', borderRadius: 12, padding: '0 16px', fontWeight: 700, cursor: 'pointer', display: 'flex', alignItems: 'center', gap: 4 }}>
                <Plus size={16} /> Добавить
              </button>
            </div>
            <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
              {donors.map((d, i) => (
                <div key={i} style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', background: 'rgba(0,0,0,0.3)', border: '1px solid rgba(255,255,255,0.06)', borderRadius: 12, padding: '10px 14px', fontSize: 14 }}>
                  <span style={{ color: '#fff', fontWeight: 600 }}>{d}</span>
                  <button onClick={() => removeDonor(i)} style={{ background: 'none', border: 'none', color: 'rgba(255,255,255,0.4)', cursor: 'pointer' }}>
                    <Trash2 size={16} />
                  </button>
                </div>
              ))}
            </div>
          </div>

          {/* MULTI-TARGET CHANNELS (UP TO 3 CHANNELS SIMULTANEOUSLY) */}
          <div style={{ background: 'rgba(255,255,255,0.03)', border: '1px solid rgba(255,255,255,0.08)', borderRadius: 20, padding: 24 }}>
            <h3 style={{ fontSize: 16, fontWeight: 700, color: '#fff', marginBottom: 6 }}>
              📢 Мои каналы для публикации (до 3-х одновременно)
            </h3>
            <p style={{ fontSize: 12, color: 'rgba(255,255,255,0.4)', marginBottom: 14 }}>
              Каждый товар будет одновременно публиковаться во все добавленные каналы.
            </p>

            {targetChannels.length < 3 && (
              <div style={{ display: 'flex', gap: 8, marginBottom: 14 }}>
                <input
                  type="text"
                  value={newTarget}
                  onChange={e => setNewTarget(e.target.value)}
                  placeholder="@my_store_2"
                  onKeyDown={e => e.key === 'Enter' && addTargetChannel()}
                  style={{ flex: 1, background: 'rgba(0,0,0,0.4)', border: '1px solid rgba(255,255,255,0.1)', borderRadius: 12, padding: '10px 14px', color: '#fff', fontSize: 14, outline: 'none' }}
                />
                <button onClick={addTargetChannel} style={{ background: 'rgba(16,185,129,0.2)', border: '1px solid rgba(16,185,129,0.4)', color: '#10b981', borderRadius: 12, padding: '0 16px', fontWeight: 700, cursor: 'pointer', display: 'flex', alignItems: 'center', gap: 4 }}>
                  <Plus size={16} /> Канал
                </button>
              </div>
            )}

            <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
              {targetChannels.map((t, idx) => (
                <div key={idx} style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', background: 'rgba(0,0,0,0.3)', border: '1px solid rgba(16,185,129,0.2)', borderRadius: 12, padding: '10px 14px', fontSize: 14 }}>
                  <span style={{ color: '#10b981', fontWeight: 700 }}>Канал #{idx + 1}: {t}</span>
                  {targetChannels.length > 1 && (
                    <button onClick={() => removeTargetChannel(idx)} style={{ background: 'none', border: 'none', color: 'rgba(255,255,255,0.4)', cursor: 'pointer' }}>
                      <Trash2 size={16} />
                    </button>
                  )}
                </div>
              ))}
            </div>
          </div>

          {/* AI Prompt */}
          <div style={{ background: 'rgba(255,255,255,0.03)', border: '1px solid rgba(255,255,255,0.08)', borderRadius: 20, padding: 24 }}>
            <h3 style={{ fontSize: 16, fontWeight: 700, color: '#fff', marginBottom: 12, display: 'flex', alignItems: 'center', gap: 8 }}>
              <Sparkles size={18} color="#f4a623" /> Промт для AI-рерайта товара
            </h3>
            <textarea
              rows={4}
              value={promptRules}
              onChange={e => setPromptRules(e.target.value)}
              placeholder="Задайте стиль описания товара..."
              style={{ width: '100%', background: 'rgba(0,0,0,0.4)', border: '1px solid rgba(255,255,255,0.1)', borderRadius: 12, padding: 14, color: '#fff', fontSize: 13, outline: 'none', lineHeight: 1.5, resize: 'vertical' }}
            />
          </div>
        </div>

        {/* Right Column */}
        <div style={{ display: 'flex', flexDirection: 'column', gap: 20 }}>
          {/* Pricing Markups */}
          <div style={{ background: 'rgba(255,255,255,0.03)', border: '1px solid rgba(255,255,255,0.08)', borderRadius: 20, padding: 24 }}>
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 16 }}>
              <h3 style={{ fontSize: 16, fontWeight: 700, color: '#fff', display: 'flex', alignItems: 'center', gap: 8 }}>
                <DollarSign size={18} color="#f4a623" /> Настройка наценки и цен
              </h3>
              <span style={{ fontSize: 12, color: '#f4a623', fontWeight: 700, background: 'rgba(244,166,35,0.12)', padding: '3px 8px', borderRadius: 6, border: '1px solid rgba(244,166,35,0.3)' }}>
                {priceMode === 'single' ? `+${singleMarkupPct}% к рознице` : 'Прайс-лист'}
              </span>
            </div>

            {/* Mode Switcher */}
            <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr 1fr', gap: 6, background: 'rgba(0,0,0,0.4)', padding: 4, borderRadius: 12, marginBottom: 16 }}>
              <button
                type="button"
                onClick={() => {
                  setPriceMode('single');
                  saveUserSavedConfig({ priceMode: 'single' });
                }}
                style={{
                  background: priceMode === 'single' ? '#f4a623' : 'transparent',
                  color: priceMode === 'single' ? '#000' : 'rgba(255,255,255,0.7)',
                  fontWeight: priceMode === 'single' ? 800 : 500,
                  fontSize: 12, padding: '8px 6px', borderRadius: 8, border: 'none', cursor: 'pointer', transition: 'all 0.15s'
                }}
              >
                💰 Единая цена
              </button>
              <button
                type="button"
                onClick={() => {
                  setPriceMode('opt_retail');
                  saveUserSavedConfig({ priceMode: 'opt_retail' });
                }}
                style={{
                  background: priceMode === 'opt_retail' ? '#f4a623' : 'transparent',
                  color: priceMode === 'opt_retail' ? '#000' : 'rgba(255,255,255,0.7)',
                  fontWeight: priceMode === 'opt_retail' ? 800 : 500,
                  fontSize: 12, padding: '8px 6px', borderRadius: 8, border: 'none', cursor: 'pointer', transition: 'all 0.15s'
                }}
              >
                🏷️ Опт + Розница
              </button>
              <button
                type="button"
                onClick={() => {
                  setPriceMode('three_tier');
                  saveUserSavedConfig({ priceMode: 'three_tier' });
                }}
                style={{
                  background: priceMode === 'three_tier' ? '#f4a623' : 'transparent',
                  color: priceMode === 'three_tier' ? '#000' : 'rgba(255,255,255,0.7)',
                  fontWeight: priceMode === 'three_tier' ? 800 : 500,
                  fontSize: 12, padding: '8px 6px', borderRadius: 8, border: 'none', cursor: 'pointer', transition: 'all 0.15s'
                }}
              >
                📊 3 уровня цен
              </button>
            </div>

            {/* SINGLE PRICE MODE (Рекомендуемый для обычного розничного магазина) */}
            {priceMode === 'single' && (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
                <div>
                  <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 6 }}>
                    <label style={{ fontSize: 13, color: 'rgba(255,255,255,0.8)', fontWeight: 600 }}>
                      📈 Наценка к основной (рыночной) цене товара:
                    </label>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 4 }}>
                      <input
                        type="number" min={0} max={500}
                        value={singleMarkupPct}
                        onChange={e => {
                          const v = Number(e.target.value);
                          setSingleMarkupPct(v);
                          saveUserSavedConfig({ singleMarkupPct: v });
                        }}
                        style={{
                          width: 60, background: 'rgba(0,0,0,0.5)', border: '1px solid rgba(244,166,35,0.4)',
                          borderRadius: 8, padding: '4px 6px', color: '#f4a623', fontSize: 13, fontWeight: 800, textAlign: 'center', outline: 'none'
                        }}
                      />
                      <span style={{ color: '#f4a623', fontWeight: 700, fontSize: 13 }}>%</span>
                    </div>
                  </div>
                  <input
                    type="range" min="0" max="200" value={singleMarkupPct}
                    onChange={e => {
                      const v = Number(e.target.value);
                      setSingleMarkupPct(v);
                      saveUserSavedConfig({ singleMarkupPct: v });
                    }}
                    style={{ width: '100%', accentColor: '#f4a623' }}
                  />
                  {/* Preset buttons */}
                  <div style={{ display: 'flex', gap: 6, marginTop: 8, flexWrap: 'wrap' }}>
                    {[0, 10, 20, 30, 40, 50, 70, 100].map(pct => (
                      <button
                        key={pct}
                        type="button"
                        onClick={() => {
                          setSingleMarkupPct(pct);
                          saveUserSavedConfig({ singleMarkupPct: pct });
                        }}
                        style={{
                          background: singleMarkupPct === pct ? 'rgba(244,166,35,0.25)' : 'rgba(255,255,255,0.04)',
                          border: `1px solid ${singleMarkupPct === pct ? '#f4a623' : 'rgba(255,255,255,0.08)'}`,
                          color: singleMarkupPct === pct ? '#fff' : 'rgba(255,255,255,0.6)',
                          fontSize: 11, fontWeight: singleMarkupPct === pct ? 700 : 500,
                          padding: '3px 8px', borderRadius: 6, cursor: 'pointer'
                        }}
                      >
                        +{pct}%
                      </button>
                    ))}
                  </div>
                </div>

              </div>
            )}

            {/* OPT + RETAIL MODE */}
            {priceMode === 'opt_retail' && (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
                <div>
                  <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 4 }}>
                    <label style={{ fontSize: 13, color: 'rgba(255,255,255,0.7)' }}>📦 Наценка Опт (+{wholesalePct}%)</label>
                    <span style={{ color: '#f4a623', fontWeight: 700 }}>+{wholesalePct}%</span>
                  </div>
                  <input
                    type="range" min="0" max="100" value={wholesalePct}
                    onChange={e => {
                      const v = Number(e.target.value);
                      setWholesalePct(v);
                      saveUserSavedConfig({ wholesalePct: v });
                    }}
                    style={{ width: '100%', accentColor: '#f4a623' }}
                  />
                </div>

                <div>
                  <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 4 }}>
                    <label style={{ fontSize: 13, color: 'rgba(255,255,255,0.7)' }}>🏷️ Наценка Розница (+{retailPct}%)</label>
                    <span style={{ color: '#10b981', fontWeight: 700 }}>+{retailPct}%</span>
                  </div>
                  <input
                    type="range" min="0" max="200" value={retailPct}
                    onChange={e => {
                      const v = Number(e.target.value);
                      setRetailPct(v);
                      saveUserSavedConfig({ retailPct: v });
                    }}
                    style={{ width: '100%', accentColor: '#10b981' }}
                  />
                </div>

              </div>
            )}

            {/* THREE TIER MODE */}
            {priceMode === 'three_tier' && (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
                <div>
                  <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 4 }}>
                    <label style={{ fontSize: 13, color: 'rgba(255,255,255,0.7)' }}>📦 Наценка Опт (+{wholesalePct}%)</label>
                    <span style={{ color: '#f4a623', fontWeight: 700 }}>+{wholesalePct}%</span>
                  </div>
                  <input
                    type="range" min="0" max="100" value={wholesalePct}
                    onChange={e => {
                      const v = Number(e.target.value);
                      setWholesalePct(v);
                      saveUserSavedConfig({ wholesalePct: v });
                    }}
                    style={{ width: '100%', accentColor: '#f4a623' }}
                  />
                </div>

                <div>
                  <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 4 }}>
                    <label style={{ fontSize: 13, color: 'rgba(255,255,255,0.7)' }}>🤝 Наценка Дроп (+{dropPct}%)</label>
                    <span style={{ color: '#3b82f6', fontWeight: 700 }}>+{dropPct}%</span>
                  </div>
                  <input
                    type="range" min="0" max="150" value={dropPct}
                    onChange={e => {
                      const v = Number(e.target.value);
                      setDropPct(v);
                      saveUserSavedConfig({ dropPct: v });
                    }}
                    style={{ width: '100%', accentColor: '#3b82f6' }}
                  />
                </div>

                <div>
                  <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 4 }}>
                    <label style={{ fontSize: 13, color: 'rgba(255,255,255,0.7)' }}>🏷️ Наценка Розница (+{retailPct}%)</label>
                    <span style={{ color: '#10b981', fontWeight: 700 }}>+{retailPct}%</span>
                  </div>
                  <input
                    type="range" min="0" max="300" value={retailPct}
                    onChange={e => {
                      const v = Number(e.target.value);
                      setRetailPct(v);
                      saveUserSavedConfig({ retailPct: v });
                    }}
                    style={{ width: '100%', accentColor: '#10b981' }}
                  />
                </div>

              </div>
            )}
          </div>

          <StoreCardBuilder card={card} change={setCard} pricing={pricing} />

          {/* Copy Count & Interval */}
          <div style={{ background: 'rgba(255,255,255,0.03)', border: '1px solid rgba(255,255,255,0.08)', borderRadius: 20, padding: 24 }}>
            <h3 style={{ fontSize: 16, fontWeight: 700, color: '#fff', marginBottom: 16, display: 'flex', alignItems: 'center', gap: 8 }}>
              <Layers size={18} color="#f4a623" /> Параметры переноса и интервал
            </h3>
            
            <div style={{ display: 'flex', flexDirection: 'column', gap: 16, marginBottom: 16 }}>
              <div>
                <label style={{ fontSize: 13, color: 'rgba(255,255,255,0.7)', fontWeight: 600, display: 'block', marginBottom: 6 }}>
                  📦 Сколько постов скопировать
                </label>
                <select
                  value={copyCount}
                  onChange={e => {
                    const val = Number(e.target.value);
                    setCopyCount(val);
                    saveUserSavedConfig({ copyCount: val });
                  }}
                  style={{ width: '100%', background: 'rgba(0,0,0,0.4)', border: '1px solid rgba(255,255,255,0.1)', borderRadius: 10, padding: 10, color: '#fff', fontSize: 14 }}
                >
                  <option value={1}>1 пост — пробный запуск</option>
                  <option value={5}>5 постов</option>
                  <option value={10}>10 постов</option>
                  <option value={20}>20 постов</option>
                  <option value={50}>50 постов</option>
                  <option value={100}>100 постов</option>
                  <option value={200} disabled={enableProductModel}>200 постов</option>
                </select>
              </div>

              {/* Настраиваемый интервал с ручным вводом и пресетами */}
              <IntervalSelector
                value={intervalMinutes}
                onChange={val => {
                  setIntervalMinutes(val);
                  saveUserSavedConfig({ intervalMinutes: val });
                }}
                accentColor="#f4a623"
              />
            </div>

            {/* HYBRID MODE CHECKBOX */}
            <div style={{
              background: 'rgba(244,166,35,0.08)', border: '1px solid rgba(244,166,35,0.25)',
              borderRadius: 14, padding: 14
            }}>
              <label style={{ display: 'flex', alignItems: 'center', gap: 10, cursor: 'pointer', fontSize: 13, color: '#fff', fontWeight: 600 }}>
                <input
                  type="checkbox"
                  checked={enableLiveMonitoringAfterBatch}
                  onChange={e => setEnableLiveMonitoringAfterBatch(e.target.checked)}
                  style={{ width: 18, height: 18, accentColor: '#f4a623' }}
                />
                <span>После импорта ({copyCount} с каждого канала) следить за новыми товарами до остановки или перезапуска сервера</span>
              </label>
            </div>
          </div>

          <p style={{ color: "#94a3b8", fontSize: 13 }}>Используем фото донора. Генерация на модель отключена.</p>
          <ProductParserSettings enabled={enableProductModel} disabled={true} onChange={value => { setEnableProductModel(value); localStorage.setItem('product-model-store', String(value)); }} />
          {/* 🛡️ УМНАЯ ОЧИСТКА ВОДЯНЫХ ЗНАКОВ И БРЕНДИРОВАНИЕ (AI INPAINTING) */}
          <div style={{
            background: 'linear-gradient(135deg, rgba(16,185,129,0.12), rgba(0,0,0,0.6))',
            border: '1px solid rgba(16,185,129,0.35)',
            borderRadius: 20, padding: 22,
            boxShadow: '0 4px 20px rgba(0,0,0,0.3)'
          }}>
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 12 }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
                <span style={{ fontSize: 24 }}>🛡️</span>
                <div>
                  <div style={{ fontSize: 16, fontWeight: 800, color: '#fff', display: 'flex', alignItems: 'center', gap: 8 }}>
                    Умная очистка водяных знаков и брендирование (AI Inpainting)
                    <span style={{
                      background: 'rgba(16,185,129,0.2)', color: '#10b981', border: '1px solid #10b981',
                      fontSize: 10, fontWeight: 800, padding: '2px 8px', borderRadius: 6
                    }}>
                      ИСХОДНОЕ РАЗРЕШЕНИЕ • 0 ₽
                    </span>
                  </div>
                  <div style={{ fontSize: 12, color: 'rgba(255,255,255,0.6)', marginTop: 2 }}>
                    Затирает чужие логотипы и водяные знаки нейро-ластиком + накладывает стильный шильдик вашего магазина. <strong>Без замыливания и искажений ткани!</strong>
                  </div>
                </div>
              </div>
              <span style={{
                background: 'linear-gradient(135deg, #10b981, #059669)',
                color: '#fff', fontSize: 11, fontWeight: 900,
                padding: '4px 10px', borderRadius: 8, letterSpacing: 0.5
              }}>
                ЛОКАЛЬНАЯ ОБРАБОТКА
              </span>
            </div>

            <div style={{
              background: 'rgba(255,255,255,0.04)', borderRadius: 14, padding: 14, marginTop: 10,
              border: enableVton ? '1px solid rgba(16,185,129,0.5)' : '1px solid rgba(255,255,255,0.08)'
            }}>
              <label style={{ display: 'flex', alignItems: 'center', gap: 12, cursor: 'pointer', fontSize: 14, color: '#fff', fontWeight: 700 }}>
                <input
                  type="checkbox"
                  checked={enableVton}
                  onChange={e => {
                    setEnableVton(e.target.checked);
                    saveUserSavedConfig({ enableVton: e.target.checked });
                  }}
                  style={{ width: 22, height: 22, accentColor: '#10b981', cursor: 'pointer' }}
                />
                <div>
                  <span style={{ color: enableVton ? '#10b981' : '#fff' }}>
                    {enableVton ? '✅ AI HD Upscale & Очистка фото ВКЛЮЧЕНА' : '⚪ Включить AI HD Upscale & Очистку фото (2x Разрешение + Резкость ткани)'}
                  </span>
                  <div style={{ fontSize: 11, color: 'rgba(255,255,255,0.5)', fontWeight: 400, marginTop: 2 }}>
                    Сохраняет 100% реального товара донора (без подмены одежды!). Удаляет чужие водяные знаки и повышает четкость ткани в 2 раза.
                  </div>
                </div>
              </label>

              {/* Поле настройки текста шильдика и позиции водяного знака */}
              <div style={{ marginTop: 12, display: 'flex', alignItems: 'center', gap: 14, flexWrap: 'wrap' }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                  <span style={{ fontSize: 12, color: 'rgba(255,255,255,0.7)', fontWeight: 600 }}>
                    🏷️ Текст на шильдике:
                  </span>
                  <input
                    type="text"
                    value={brandBadgeText}
                    onChange={e => {
                      setBrandBadgeText(e.target.value);
                      saveUserSavedConfig({ brandBadgeText: e.target.value });
                    }}
                    placeholder="НАШ МАГАЗИН"
                    style={{
                      background: 'rgba(0,0,0,0.5)', border: '1px solid rgba(255,255,255,0.2)',
                      borderRadius: 8, padding: '4px 12px', color: '#fff', fontSize: 12, fontWeight: 700, width: 160
                    }}
                  />
                </div>

                <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                  <span style={{ fontSize: 12, color: 'rgba(255,255,255,0.7)', fontWeight: 600 }}>
                    🎯 Где водяной знак:
                  </span>
                  <select
                    value={watermarkPosition}
                    onChange={e => {
                      setWatermarkPosition(e.target.value);
                      saveUserSavedConfig({ watermarkPosition: e.target.value });
                    }}
                    style={{
                      background: 'rgba(0,0,0,0.5)', border: '1px solid rgba(255,255,255,0.2)',
                      borderRadius: 8, padding: '4px 10px', color: '#fff', fontSize: 12, fontWeight: 600, outline: 'none', cursor: 'pointer'
                    }}
                  >
                    <option value="auto">🤖 Умный авто-поиск (везде по краям)</option>
                    <option value="middle_left">👈 Слева по центру (как VELVET)</option>
                    <option value="bottom_right">↘️ Справа внизу (как @somoniyon)</option>
                    <option value="bottom_left">↙️ Слева внизу</option>
                    <option value="middle_right">👉 Справа по центру</option>
                    <option value="both_bottom_corners">🔄 Оба нижних угла</option>
                    <option value="all_edges">🛡️ Все края (слева, справа, снизу)</option>
                  </select>
                </div>
              </div>
            </div>

            {/* Блок быстрого теста прямо в интерфейсе */}
            <div style={{ marginTop: 14, paddingTop: 14, borderTop: '1px solid rgba(255,255,255,0.08)', display: 'flex', flexDirection: 'column', gap: 10 }}>
              <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: 10 }}>
                <div style={{ fontSize: 12, color: 'rgba(255,255,255,0.7)' }}>
                  Берёт последнее фото из канала-донора и мгновенно очищает:
                </div>
                <button
                  type="button"
                  onClick={handleTestVton}
                  disabled={testingVton}
                  style={{
                    background: testingVton ? 'rgba(255,255,255,0.1)' : 'linear-gradient(135deg, #10b981, #059669)',
                    border: 'none', borderRadius: 10, padding: '8px 16px',
                    color: '#fff', fontSize: 12, fontWeight: 700, cursor: testingVton ? 'not-allowed' : 'pointer',
                    display: 'flex', alignItems: 'center', gap: 8, boxShadow: '0 2px 10px rgba(16,185,129,0.3)'
                  }}
                >
                  {testingVton ? '⏳ Очистка фото...' : '🧪 Протестировать очистку на последней вещи'}
                </button>
              </div>

              {vtonResultImg && (
                <div style={{
                  marginTop: 10, padding: 14, borderRadius: 14,
                  background: 'rgba(0,0,0,0.6)', border: '1px solid rgba(16,185,129,0.4)',
                  display: 'flex', flexDirection: 'column', gap: 10
                }}>
                  <div style={{ fontSize: 13, fontWeight: 700, color: '#10b981', display: 'flex', alignItems: 'center', gap: 6 }}>
                    🎉 Фото успешно очищено! Сравнение оригинала и результата:
                  </div>
                  <div style={{ display: 'flex', gap: 16, alignItems: 'center', flexWrap: 'wrap' }}>
                    {vtonSourceImg && (
                      <div style={{ textAlign: 'center' }}>
                        <div style={{ fontSize: 11, color: 'rgba(255,255,255,0.6)', marginBottom: 4 }}>
                          📁 Оригинал донора
                        </div>
                        <img
                          src={vtonSourceImg}
                          alt="Исходный товар"
                          style={{ width: 130, height: 160, objectFit: 'cover', borderRadius: 8, border: '1px solid rgba(255,255,255,0.3)' }}
                        />
                      </div>
                    )}
                    {vtonSourceImg && (
                      <div style={{ fontSize: 20, color: '#10b981', fontWeight: 900 }}>➔</div>
                    )}
                    <div style={{ textAlign: 'center' }}>
                      <div style={{ fontSize: 11, color: '#10b981', marginBottom: 4, fontWeight: 700 }}>
                        ✨ Результат очистки
                      </div>
                      <img
                        src={vtonResultImg}
                        alt="Результат очистки"
                        style={{ width: 130, height: 160, objectFit: 'cover', borderRadius: 10, border: '2px solid #10b981', boxShadow: '0 4px 15px rgba(16,185,129,0.4)' }}
                      />
                    </div>
                    <div style={{ fontSize: 12, color: 'rgba(255,255,255,0.7)', maxWidth: 360, lineHeight: 1.5 }}>
                      ✨ Водяной знак донора <strong>бесследно затерт</strong>.<br/>
                      ✨ Наложен стильный шильдик вашего бренда.<br/>
                      ✨ Оригинал сохранён; сравните детали товара до и после.<br/>
                      ✨ Качество зависит от расположения знака и фона.
                    </div>
                  </div>
                </div>
              )}

              {vtonError && (
                <div style={{ color: '#ef4444', fontSize: 12, marginTop: 6 }}>
                  ❌ {vtonError}
                </div>
              )}
            </div>
          </div>

          {/* VIP AI VIDEO GENERATION BLOCK */}
          <div style={{
            background: 'linear-gradient(135deg, rgba(230,57,70,0.12), rgba(0,0,0,0.5))',
            border: '1px solid rgba(230,57,70,0.3)',
            borderRadius: 20, padding: 22,
            boxShadow: '0 4px 20px rgba(0,0,0,0.3)'
          }}>
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 12 }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
                <span style={{ fontSize: 22 }}>🎬</span>
                <div>
                  <div style={{ fontSize: 15, fontWeight: 800, color: '#fff' }}>
                    AI Видео-генерация контента (Image-to-Video)
                  </div>
                  <div style={{ fontSize: 12, color: 'rgba(255,255,255,0.45)' }}>
                    Создает видео-обзор из фото товара и делает отдельный видео-пост
                  </div>
                </div>
              </div>
              <span style={{
                background: 'linear-gradient(135deg, #f59e0b, #d97706)',
                color: '#000', fontSize: 10, fontWeight: 900,
                padding: '3px 8px', borderRadius: 6, letterSpacing: 0.5
              }}>
                👑 VIP / MAX
              </span>
            </div>

            <label style={{ display: 'flex', alignItems: 'center', gap: 10, cursor: 'pointer', fontSize: 13, color: '#fff', fontWeight: 600, marginTop: 10 }}>
              <input
                type="checkbox"
                checked={enableVideoGen}
                onChange={e => {
                  setEnableVideoGen(e.target.checked);
                  saveUserSavedConfig({ enableVideoGen: e.target.checked });
                }}
                style={{ width: 18, height: 18, accentColor: '#e63946' }}
              />
              <span>Включить создание промо-видео (пост с фото + второй пост с видео)</span>
            </label>

            {enableVideoGen && (
              <div style={{ marginTop: 14, paddingTop: 14, borderTop: '1px solid rgba(255,255,255,0.08)', display: 'flex', flexDirection: 'column', gap: 12 }}>
                <div style={{ display: 'flex', gap: 12, alignItems: 'center', flexWrap: 'wrap' }}>
                  <label style={{ fontSize: 12, color: 'rgba(255,255,255,0.7)', fontWeight: 600 }}>Движок генерации:</label>
                  <select
                    value={videoProvider}
                    onChange={e => {
                      const val = e.target.value as VideoProvider;
                      setVideoProvider(val);
                      saveUserSavedConfig({ videoProvider: val });
                    }}
                    style={{ flex: 1, minWidth: 200, background: 'rgba(0,0,0,0.5)', border: '1px solid rgba(255,255,255,0.15)', borderRadius: 8, padding: '6px 12px', color: '#fff', fontSize: 12, outline: 'none' }}
                  >
                    <option value="builtin">⚡ Встроенный Turbo HD (0 ₽, моментально)</option>
                    <option value="fashion_multicolor">👗 Fashion Мульти-цвет + AI Голос</option>
                    <option value="seedance">💃 Seedance AI API (ByteDance video)</option>
                    <option value="replicate">🤖 Replicate API (Kling AI / Wan2.1)</option>
                    <option value="luma">🎥 Luma Dream Machine API</option>
                    <option value="runway">✨ Runway Gen-3 Alpha API</option>
                  </select>
                </div>

                <div style={{ display: 'flex', gap: 12, alignItems: 'center', flexWrap: 'wrap' }}>
                  <label style={{ fontSize: 12, color: 'rgba(255,255,255,0.7)', fontWeight: 600 }}>Формат видео:</label>
                  <select
                    value={videoAspectRatio}
                    onChange={e => {
                      const val = e.target.value as '9:16' | '1:1';
                      setVideoAspectRatio(val);
                      saveUserSavedConfig({ videoAspectRatio: val });
                    }}
                    style={{ background: 'rgba(0,0,0,0.5)', border: '1px solid rgba(255,255,255,0.15)', borderRadius: 8, padding: '6px 12px', color: '#fff', fontSize: 12, outline: 'none' }}
                  >
                    <option value="9:16">📱 9:16 Вертикальный (Stories / Reels)</option>
                    <option value="1:1">⬛ 1:1 Квадратный</option>
                  </select>
                </div>
              </div>
            )}
          </div>

          {/* Toggles */}
          <div style={{ background: 'rgba(255,255,255,0.03)', border: '1px solid rgba(255,255,255,0.08)', borderRadius: 20, padding: 24, display: 'flex', flexDirection: 'column', gap: 16 }}>
            <h3 style={{ fontSize: 16, fontWeight: 700, color: '#fff', marginBottom: 4 }}>
              🛡️ Дополнительные фильтры
            </h3>

            <label style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', cursor: 'pointer', fontSize: 14, color: 'rgba(255,255,255,0.8)' }}>
              <span>Игнорировать рекламные посты (AI авто-фильтр)</span>
              <input type="checkbox" checked={filterAds} onChange={e => setFilterAds(e.target.checked)} style={{ width: 18, height: 18, accentColor: '#f4a623' }} />
            </label>

            <label style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', cursor: 'pointer', fontSize: 14, color: 'rgba(255,255,255,0.8)' }}>
              <span>Скачивать и прикреплять фото товаров</span>
              <input type="checkbox" checked={downloadPhotos} onChange={e => setDownloadPhotos(e.target.checked)} style={{ width: 18, height: 18, accentColor: '#f4a623' }} />
            </label>

            {/* MINI APP SYNC TOGGLE */}
            <div style={{
              background: 'linear-gradient(135deg, rgba(230,57,70,0.12), rgba(124,58,237,0.12))',
              border: '1px solid rgba(230,57,70,0.3)', borderRadius: 14, padding: 14,
              display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginTop: 8
            }}>
              <div>
                <div style={{ fontSize: 13, fontWeight: 700, color: '#fff', display: 'flex', alignItems: 'center', gap: 6 }}>
                  <Smartphone size={16} color="#e63946" /> Дублировать в Telegram Mini App
                </div>
                <div style={{ fontSize: 11, color: 'rgba(255,255,255,0.5)', marginTop: 2 }}>
                  Посты и товары с наценкой сразу появятся на витрине Mini App
                </div>
              </div>
              <input
                type="checkbox"
                checked={syncToMiniApp}
                onChange={e => setSyncToMiniApp(e.target.checked)}
                style={{ width: 18, height: 18, accentColor: '#e63946', cursor: 'pointer' }}
              />
            </div>

            {/* ARTICLE CREATION TOGGLE */}
            <div style={{
              background: 'linear-gradient(135deg, rgba(244,166,35,0.1), rgba(244,166,35,0.05))',
              border: '1px solid rgba(244,166,35,0.3)', borderRadius: 14, padding: 14,
              display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12
            }}>
              <div style={{ flex: 1 }}>
                <div style={{ fontSize: 13, fontWeight: 700, color: '#fff', display: 'flex', alignItems: 'center', gap: 6 }}>
                  <Smartphone size={16} color="#f4a623" /> 🏷️ Создавать артикул каждому товару
                </div>
                <div style={{ fontSize: 11, color: 'rgba(255,255,255,0.5)', marginTop: 2 }}>
                  Автоматически генерирует уникальный артикул (напр. ART-0001) и сохраняет в Склад & Заказы
                </div>
                {createArticles && (
                  <div style={{ marginTop: 10, display: 'flex', alignItems: 'center', gap: 8 }}>
                    <span style={{ fontSize: 12, color: 'rgba(255,255,255,0.5)', whiteSpace: 'nowrap' }}>Префикс:</span>
                    <input
                      value={articlePrefix}
                      onChange={e => {
                        const value = e.target.value.toUpperCase().replace(/\s/g, '').slice(0, 10);
                        setArticlePrefix(value);
                        saveUserSavedConfig({ articlePrefix: value });
                      }}
                      placeholder="ART"
                      style={{
                        width: 80, background: 'rgba(0,0,0,0.4)', border: '1px solid rgba(244,166,35,0.3)',
                        borderRadius: 8, padding: '5px 10px', color: '#f4a623', fontSize: 13, fontWeight: 800,
                        outline: 'none', textAlign: 'center'
                      }}
                    />
                    <span style={{ fontSize: 11, color: 'rgba(255,255,255,0.3)' }}>→ {articlePrefix || 'ART'}-0001, {articlePrefix || 'ART'}-0002...</span>
                  </div>
                )}
              </div>
              <input
                type="checkbox"
                checked={createArticles}
                onChange={e => setCreateArticles(e.target.checked)}
                style={{ width: 18, height: 18, accentColor: '#f4a623', cursor: 'pointer', flexShrink: 0 }}
              />
            </div>

            {/* BUTTON TO OPEN MINI APP SHOWCASE */}
            <button
              onClick={() => setIsMiniAppModalOpen(true)}
              style={{
                background: 'linear-gradient(135deg, rgba(124,58,237,0.2), rgba(230,57,70,0.2))',
                border: '1px solid rgba(124,58,237,0.4)', borderRadius: 12, padding: '10px 14px',
                color: '#fff', fontSize: 13, fontWeight: 700, cursor: 'pointer',
                display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 8, marginTop: 4
              }}
            >
              <Smartphone size={16} color="#a78bfa" /> 📱 Открыть витрину Telegram Mini App
            </button>
          </div>

          {/* Buttons */}
          <div style={{ display: 'flex', gap: 12 }}>
            {taskState.isProcessing ? (
              <button
                onClick={stopImport}
                style={{
                  width: '100%', padding: 14, borderRadius: 12,
                  background: 'rgba(230,57,70,0.2)', border: '1px solid rgba(230,57,70,0.4)',
                  color: '#e63946', fontWeight: 800, fontSize: 15, cursor: 'pointer',
                  display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 8
                }}
              >
                <Square size={18} fill="currentColor" /> Остановить мгновенно
              </button>
            ) : (
              <button
                onClick={handleStartStore}
                disabled={startingProductModel}
                style={{
                  width: '100%', padding: 14, borderRadius: 12,
                  background: 'linear-gradient(135deg, #f4a623, #d97706)',
                  color: '#000', fontWeight: 800, fontSize: 15, border: 'none', cursor: 'pointer',
                  boxShadow: '0 0 30px rgba(244,166,35,0.3)',
                  display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 8
                }}
              >
                <Play size={18} /> Запустить на {targetChannels.length} {targetChannels.length === 1 ? 'канал' : 'канала'} ({copyCount} с каждого донора {enableProductModel ? '+ GPT Image 2 в фоне' : enableLiveMonitoringAfterBatch ? '+ Мониторинг' : ''})
              </button>
            )}
          </div>
        </div>
      </div>

      {/* Progress & Live Log & Prominent Countdown Timer Widget */}
      {taskState.statusMessage && (
        <div style={{ background: 'rgba(0,0,0,0.4)', border: '1px solid rgba(255,255,255,0.08)', borderRadius: 20, padding: 24 }}>
          <div style={{ fontSize: 15, fontWeight: 700, color: taskState.isLiveMonitoring ? '#10b981' : '#f4a623', marginBottom: 8, display: 'flex', alignItems: 'center', gap: 8 }}>
            {taskState.isProcessing && !taskState.isLiveMonitoring && <Loader2 className="animate-spin" size={18} />}
            {taskState.isLiveMonitoring && <Radio className="animate-pulse" size={18} color="#10b981" />}
            {taskState.statusMessage}
          </div>

          {/* LIVE COUNTDOWN TIMER BADGE */}
          {taskState.countdownSec > 0 && (
            <div style={{
              background: 'rgba(16,185,129,0.12)', border: '1px solid rgba(16,185,129,0.3)',
              borderRadius: 14, padding: '12px 18px', display: 'flex', alignItems: 'center', justifyContent: 'space-between',
              marginBottom: 16
            }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 10, color: '#10b981', fontWeight: 700, fontSize: 14 }}>
                <Clock className="animate-spin" size={18} />
                <span>Ожидание следующей публикации в каналы...</span>
              </div>
              <div style={{ fontFamily: "'Space Grotesk', monospace", fontSize: 20, fontWeight: 800, color: '#10b981' }}>
                ⏳ {formatCountdown(taskState.countdownSec)}
              </div>
            </div>
          )}

          {taskState.total > 0 && (
            <div style={{ marginBottom: 16 }}>
              <div style={{ height: 8, background: 'rgba(255,255,255,0.1)', borderRadius: 10, overflow: 'hidden', marginBottom: 8 }}>
                <div style={{ height: '100%', background: '#f4a623', width: `${(taskState.current / taskState.total) * 100}%`, transition: 'width 0.3s' }} />
              </div>
              <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 12, color: 'rgba(255,255,255,0.5)' }}>
                <span>Опубликовано: {taskState.current} из {taskState.total} постов</span>
                <span>Целевых каналов: {targetChannels.length}</span>
              </div>
            </div>
          )}

          {taskState.logs.length > 0 && (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 10, maxHeight: 300, overflowY: 'auto' }}>
              {taskState.logs.map((log, i) => (
                <div key={i} style={{ background: 'rgba(255,255,255,0.03)', padding: 14, borderRadius: 12, fontSize: 13, borderLeft: log.status === 'published' ? '4px solid #10b981' : '4px solid #e63946' }}>
                  <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 4 }}>
                    <span style={{ color: '#fff', fontWeight: 700 }}>{log.title}</span>
                    <span style={{ color: 'rgba(255,255,255,0.4)', fontSize: 11 }}>{log.time}</span>
                  </div>
                  {log.mediaCount > 0 && (
                    <div style={{ color: '#f4a623', fontSize: 11, fontWeight: 600, marginTop: 4 }}>
                      🖼️ Прикреплено {log.mediaCount} {log.mediaCount === 1 ? 'фото/видео' : 'фото в галерее-альбоме'}
                    </div>
                  )}
                  {log.processed && (
                    <div style={{ color: 'rgba(255,255,255,0.7)', whiteSpace: 'pre-wrap', lineHeight: 1.5, marginTop: 4 }}>
                      {log.processed}
                    </div>
                  )}
                  {(log.status === 'skipped' || log.status === 'error') && (
                    <div style={{ color: '#f4a623', fontSize: 12 }}>{log.detail || log.text}</div>
                  )}
                  {log.status === 'skipped_ad' && (
                    <div style={{ color: '#f4a623', fontSize: 12 }}>⚠️ Пропущен (содержит рекламу)</div>
                  )}
                  {log.status === 'skipped_duplicate' && (
                    <div style={{ color: '#e63946', fontSize: 12 }}>🛡️ Пропущен (дубликат: {log.detail})</div>
                  )}

                  {/* Ссылка на пост в доноре */}
                  {log.id && (log.donor || donors[0]) && (
                    <div style={{ marginTop: 8, display: 'flex', gap: 8, flexWrap: 'wrap' }}>
                      <a
                        href={`https://t.me/${(log.donor || donors[0]).replace('@', '')}/${log.id}`}
                        target="_blank"
                        rel="noopener noreferrer"
                        style={{
                          background: 'rgba(244,166,35,0.12)', border: '1px solid rgba(244,166,35,0.3)',
                          borderRadius: 6, padding: '3px 8px', color: '#f4a623', fontSize: 11, fontWeight: 700,
                          textDecoration: 'none', display: 'inline-flex', alignItems: 'center', gap: 4
                        }}
                      >
                        <ExternalLink size={11} /> Пост в канале-доноре ({(log.donor || donors[0])})
                      </a>
                    </div>
                  )}
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {/* TELEGRAM MINI APP SHOWCASE MODAL */}
      <MiniAppShowcaseModal
        isOpen={isMiniAppModalOpen}
        onClose={() => setIsMiniAppModalOpen(false)}
      />

      {/* PERSISTENT ACTION HISTORY PANEL */}
      <ActionHistoryPanel />
    </div>
  );
};


