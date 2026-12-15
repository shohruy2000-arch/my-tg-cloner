import { AppConfig, ProcessedPost } from '../types';
import { rewriteContent, SmartPricePayload } from './geminiService';

import { apiService } from './apiService';

/**
 * Абсолютная зачистка текста донора от телефонов, чужих ссылок, павильонов и рыночных маркеров.
 */
export const sanitizeDonorContent = (text: string, allowedBotUsername?: string): string => {
  if (!text) return '';

  const botClean = allowedBotUsername?.trim().replace(/^@/, '').toLowerCase();

  const phoneRuRegex = /(?:\+?7|8)[\s\-\(]*\d{3}[\s\-\)]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2}/;
  const phoneIntlRegex = /\+?\d{1,3}[\s\-\(]*\d{2,4}[\s\-\)]*[\d\s\-]{5,10}\d/;
  const phoneKeywordRegex = /(?:тел(?:ефон)?|сот(?:овый)?|моб(?:ильный)?|ва(?:т|тс)?апп?|whatsapp|wa|viber|вайбер|tg|контакт[ы]?|номер|связь|звон[ок]?|заказ[ы]?)[\s\:\-—\.\(]*\+?[\d\s\-\(\)]{7,}\d/i;

  const marketKeywordsRegex = /(?:садовод|тк\s*садовод|тяк(?:\s*москва)?|люблино|дубровка|южные\s*ворота|апрашка|апраксин|таганский\s*ряд|линия\s*\d+|корпус\s*[а-яё\d]+|павильон\s*[\w\-]+|место\s*[\w\-]+|этаж\s*\d+|контейнер\s*[\w\-]+)/i;
  const pavilionCodeRegex = /\b[А-Яа-яA-Za-z]{1,3}\s*[-–—]\s*\d+[А-Яа-яA-Za-z]?\s*[-–—]\s*\d+\b/;

  const donorCtaRegex = /^(?:[🛍️🛒👉👆📞📲☎️✅▪️•\*\s]*)(?:для\s*(?:оформления\s*)?заказа|оформить\s*заказ|заказ[ы]?\s*принимает|менеджер|по\s*вопросам\s*заказа|связаться|написать|бронь(?:\s*от)?|сборка|минималк[а-я]*|прямой\s*поставщик|поставщик|рынок|садовод|отправка\s*(?:по\s*всей\s*россии|автобусами|тк)|самовывоз|штучно\s*(?:от|по))[\s\:\-—\.\*]*$/i;
  const supplierRawPriceRegex = /^(?:[▪️•\*\s]*)(?:штучно|опт(?:ом)?)\s*[:\-—]?\s*\d+.*$/i;
  const donorHashtagsRegex = /#(?:садовод|velvet|тяк|рынок|поставщик|люблино|дубровка|женскаяодежда_садовод|мужскаяодежда_садовод|тксадовод|вещисадовод|одеждасадовод)[\w]*/gi;
  const danglingIconsRegex = /^[🛍️🛒👉👆📞📲☎️✅▪️•\-–—\s\*\#]+$/;

  const lines = text.split('\n');
  const cleanedLines: string[] = [];

  for (const line of lines) {
    const stripped = line.trim();
    if (!stripped) {
      cleanedLines.push('');
      continue;
    }

    // 1. Проверка на телефоны
    if (phoneRuRegex.test(stripped) || phoneKeywordRegex.test(stripped) || phoneIntlRegex.test(stripped)) {
      continue;
    }

    // 2. Проверка на призывы донора к заказу
    if (donorCtaRegex.test(stripped)) {
      continue;
    }

    // 3. Сырые цены поставщика
    if (supplierRawPriceRegex.test(stripped)) {
      continue;
    }

    // 4. Рыночные локации и павильоны
    if (marketKeywordsRegex.test(stripped) || pavilionCodeRegex.test(stripped)) {
      continue;
    }

    // 5. Очистка Markdown-ссылок
    let lineClean = line.replace(/\[([^\]]*)\]\((https?:\/\/[^\)]+)\)/g, (match, _linkText, url) => {
      if (botClean && url.toLowerCase().includes(botClean)) {
        return match;
      }
      return '';
    });

    // 6. Очистка прямых URL
    lineClean = lineClean.replace(/https?:\/\/\S+/g, (url) => {
      if (botClean && url.toLowerCase().includes(botClean)) {
        return url;
      }
      return '';
    });

    // 7. Очистка чужих упоминаний @username
    lineClean = lineClean.replace(/@[\w_]+/g, (mention) => {
      const uname = mention.replace(/^@/, '').toLowerCase();
      if (botClean && botClean === uname) {
        return mention;
      }
      return '';
    });

    // 8. Донорские хэштеги
    lineClean = lineClean.replace(donorHashtagsRegex, '');

    // 9. Висячие символы
    const lineSub = lineClean.replace(/[\*\_`]/g, '').trim();
    if (donorCtaRegex.test(lineSub) || danglingIconsRegex.test(lineClean)) {
      continue;
    }

    if (lineClean.trim()) {
      cleanedLines.push(lineClean.trimEnd());
    } else {
      cleanedLines.push('');
    }
  }

  return cleanedLines.join('\n').replace(/\n{3,}/g, '\n\n').trim();
};

export const processSinglePost = async (
  rawText: string,
  config: AppConfig,
  isTestMode: boolean = false,
  customPrompt?: string,
  isStoreMode: boolean = false
): Promise<ProcessedPost & { calculatedPrice?: number; wholesalePrice?: number; dropPrice?: number }> => {
  const id = Math.random().toString(36).substr(2, 9);
  let errorMessage: string | undefined;

  // 1. Извлекаем цены донора из сырого текста ДО очистки
  let smartPrices: SmartPricePayload | null = null;
  let quoteRequest;
  let originalPrice: number | null = null;
  if (isStoreMode || config.pricing?.mode) {
    const rules = config.pricing;
    const mode = rules.mode || 'single';
    const symbol = rules.currencySymbol || '₽';
    quoteRequest = {
      source: rawText, currency: symbol, price_mode: mode,
      single_markup: rules.singleMarkupPercent ?? rules.retailPercent,
      retail_markup: rules.retailPercent, wholesale_markup: rules.wholesalePercent,
      drop_markup: rules.dropPercent,
    };
    const quote = await apiService.storePreview(JSON.stringify(quoteRequest));
    if (quote.prices && quote.base) {
      originalPrice = quote.base;
      smartPrices = { mode, symbol, retail: quote.prices.retail, singlePrice: quote.prices.retail,
        opt: quote.prices.wholesale, drop: quote.prices.drop };
    } else if (isStoreMode) throw new Error(quote.error || 'Проверьте цену');
  }

  // 2. Предварительная зачистка текста донора перед отправкой в AI (удаляем телефоны, ссылки, павильоны)
  const cleanInputText = sanitizeDonorContent(rawText, config.telegramBotToken);
  let processedText = cleanInputText;

  const prices = smartPrices ? {
    mode: smartPrices.mode,
    opt: smartPrices.opt,
    drop: smartPrices.drop,
    retail: smartPrices.retail,
    singlePrice: smartPrices.singlePrice,
    symbol: smartPrices.symbol,
  } : null;



  const useOriginalOnError = config.useOriginalOnError !== undefined ? config.useOriginalOnError : true;

  // 3. AI Processing
  let aiSuccess = true;
  if (config.useAI) {
    try {
      processedText = await rewriteContent(
        cleanInputText,
        smartPrices,
        config.removeLinks,
        customPrompt
      );
      // Финишная гарантированная зачистка ПОСЛЕ работы AI
      processedText = sanitizeDonorContent(processedText, config.telegramBotToken);
    } catch (e: any) {
      console.error("AI Generation failed:", e);
      aiSuccess = false;
      errorMessage = e.message || "Ошибка AI";
      processedText = cleanInputText;
    }
  }

  // Render the verified amounts even if AI returned a wrong number with a valid currency.
  if (smartPrices && quoteRequest) {
    const card = await apiService.storePreview(JSON.stringify({ ...quoteRequest, body: processedText }));
    if (!card.text) throw new Error(card.error || 'Проверьте цену');
    processedText = card.text;
  }

  // 4. Determine status
  let status: 'success' | 'error' | 'pending_retry' = 'success';
  if (config.useAI && !aiSuccess && !useOriginalOnError) {
    status = 'pending_retry';
  } else if (isTestMode && config.telegramBotToken) {
    console.warn('[security] test-mode direct Telegram publish disabled, use backend /batch/send');
  }

  return {
    id,
    originalContent: rawText,
    processedContent: processedText,
    originalPrice,
    calculatedPrices: prices ? {
      opt: prices.opt || prices.retail,
      drop: prices.drop || prices.retail,
      retail: prices.retail
    } : null,
    calculatedPrice: smartPrices?.retail,
    wholesalePrice: smartPrices?.opt,
    dropPrice: smartPrices?.drop,
    status,
    timestamp: new Date().toISOString(),
    source: config.sourceType,
    errorMessage
  };
};