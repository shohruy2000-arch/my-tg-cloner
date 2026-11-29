/**
 * services/taskExecutionService.ts
 *
 * Глобальный сервис выполнения парсинга и переноса постов.
 * Хранит состояние активного переноса в памяти приложения и синхронизирует его
 * с сервером через /api/tasks/* для полного кросс-девайс управления (ПК ↔ Телефон).
 *
 * Позволяет запустить перенос с ПК, уйти, зайти с телефона и остановить или отследить процесс!
 */

import { apiService } from './apiService';

export interface ActiveTaskState {
  isProcessing: boolean;
  isLiveMonitoring: boolean;
  module: 'store' | 'parser';
  donors: string[];
  targets: string[];  // Поддержка до 3-х каналов публикации одновременно
  current: number;
  total: number;
  countdownSec: number;
  statusMessage: string;
  logs: any[];
}

class TaskExecutionService {
  private storeTask: ActiveTaskState = {
    isProcessing: false,
    isLiveMonitoring: false,
    module: 'store',
    donors: ['@somoniyon1998'],
    targets: ['@my_store'],
    current: 0,
    total: 0,
    countdownSec: 0,
    statusMessage: '',
    logs: [],
  };

  private parserTask: ActiveTaskState = {
    isProcessing: false,
    isLiveMonitoring: false,
    module: 'parser',
    donors: ['@durov'],
    targets: ['@my_channel'],
    current: 0,
    total: 0,
    countdownSec: 0,
    statusMessage: '',
    logs: [],
  };

  private storeCancelled: boolean = false;
  private parserCancelled: boolean = false;
  private listeners: Set<() => void> = new Set();
  private pollIntervalId: any = null;
  private isMasterRunner: boolean = false; // true если именно этот браузер исполняет цикл постов
  private taskStartedAt: number = 0;

  constructor() {
    this.startStatusPolling();
  }

  public getStoreState(): ActiveTaskState {
    return this.storeTask;
  }

  public getParserState(): ActiveTaskState {
    return this.parserTask;
  }

  public startStoreTask() {
    this.storeCancelled = false;
    this.isMasterRunner = true;
    this.taskStartedAt = Date.now();
    this.updateStoreState({
      isProcessing: true,
      isLiveMonitoring: false,
      countdownSec: 0,
      statusMessage: 'Запуск процесса...',
    });
    return apiService.startTask({
      module: 'store',
      donor: this.storeTask.donors[0] || '',
      targets: this.storeTask.targets,
      total: this.storeTask.total,
    }).catch(error => { this.stopStore(true); throw error; });
  }

  public stopStore(remoteOnly: boolean = false) {
    this.storeCancelled = true;
    this.isMasterRunner = false;
    this.updateStoreState({
      isProcessing: false,
      isLiveMonitoring: false,
      countdownSec: 0,
      statusMessage: '⏹ Процесс переноса мгновенно остановлен'
    });
    if (!remoteOnly) {
      apiService.stopTask().catch(() => {});
    }
  }

  public isStoreCancelled(): boolean {
    return this.storeCancelled || !this.storeTask.isProcessing;
  }

  public startParserTask() {
    this.parserCancelled = false;
    this.isMasterRunner = true;
    this.taskStartedAt = Date.now();
    this.updateParserState({
      isProcessing: true,
      isLiveMonitoring: false,
      countdownSec: 0,
      statusMessage: 'Запуск процесса...',
    });
    return apiService.startTask({
      module: 'parser',
      donor: this.parserTask.donors[0] || '',
      targets: this.parserTask.targets,
      total: this.parserTask.total,
    }).catch(error => { this.stopParser(true); throw error; });
  }

  public followServerTask(module: 'store' | 'parser', donors: string[], targets: string[], total: number) {
    this.isMasterRunner = false;
    this.taskStartedAt = Date.now();
    const state = {isProcessing: true, isLiveMonitoring: false, donors, targets, total, current: 0, countdownSec: 0, logs: [], statusMessage: 'Фоновая обработка на сервере…'};
    if (module === 'store') { this.storeCancelled = false; this.updateStoreState(state); }
    else { this.parserCancelled = false; this.updateParserState(state); }
  }

  public async startAutonomousServerTask(payload: Record<string, any>) {
    const module: 'store' | 'parser' = payload.module === 'parser' ? 'parser' : 'store';
    const donors = payload.donors || (payload.donor ? [payload.donor] : []);
    const targets = payload.targets || [];
    const total = Number(payload.limit || payload.total || 5);

    this.followServerTask(module, donors, targets, total);

    try {
      const res = await apiService.startTask({
        ...payload,
        run_on_server: true,
      });
      return res;
    } catch (error) {
      if (module === 'store') this.stopStore(true);
      else this.stopParser(true);
      throw error;
    }
  }

  public stopParser(remoteOnly: boolean = false) {
    this.parserCancelled = true;
    this.isMasterRunner = false;
    this.updateParserState({
      isProcessing: false,
      isLiveMonitoring: false,
      countdownSec: 0,
      statusMessage: '⏹ Парсинг мгновенно остановлен пользователем'
    });
    if (!remoteOnly) {
      apiService.stopTask().catch(() => {});
    }
  }

  public isParserCancelled(): boolean {
    return this.parserCancelled || !this.parserTask.isProcessing;
  }

  public updateStoreState(partial: Partial<ActiveTaskState>) {
    this.storeTask = { ...this.storeTask, ...partial };
    this.notify();
    if (this.isMasterRunner && (partial.isProcessing !== undefined || partial.current !== undefined)) {
      this.syncWithServer('store');
    }
  }

  public updateParserState(partial: Partial<ActiveTaskState>) {
    this.parserTask = { ...this.parserTask, ...partial };
    this.notify();
    if (this.isMasterRunner && (partial.isProcessing !== undefined || partial.current !== undefined)) {
      this.syncWithServer('parser');
    }
  }

  public subscribe(listener: () => void) {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  }

  private notify() {
    this.listeners.forEach(l => l());
  }

  // Синхронизация с сервером
  private async syncWithServer(module: 'store' | 'parser') {
    const task = module === 'store' ? this.storeTask : this.parserTask;
    try {
      await apiService.syncTaskProgress({
        is_running: task.isProcessing,
        is_live_monitoring: task.isLiveMonitoring,
        module: module,
        donor: task.donors[0] || '',
        targets: task.targets,
        current: task.current,
        total: task.total,
        status_message: task.statusMessage,
        countdown_sec: task.countdownSec,
      });
    } catch {
      // Игнорируем сетевые сбои в фоне
    }
  }

  // Фоновый поллинг для синхронизации ПК и телефона
  private startStatusPolling() {
    if (this.pollIntervalId) return;
    const pollOnce = async () => {
      try {
        if (typeof localStorage !== 'undefined' && !localStorage.getItem('ghostpost_auth')) {
          return;
        }

        const serverStatus = await apiService.getTaskStatus();
        if (!serverStatus) return;

        // Если сервер сигнализирует should_stop, а мы локально выполняли задачу — останавливаем
        if (serverStatus.should_stop) {
          // Защита от устаревших флагов: если остановка на сервере произошла ДО старта текущей задачи, игнорируем!
          const stopTime = serverStatus.updated_at ? new Date(serverStatus.updated_at).getTime() : 0;
          if (this.taskStartedAt && stopTime < this.taskStartedAt) {
            return;
          }

          if (this.isMasterRunner) {
            if (this.storeTask.isProcessing) {
              this.storeCancelled = true;
              this.updateStoreState({
                isProcessing: false,
                isLiveMonitoring: false,
                statusMessage: '⏹ Остановлено удаленно через телефон'
              });
            }
            if (this.parserTask.isProcessing) {
              this.parserCancelled = true;
              this.updateParserState({
                isProcessing: false,
                isLiveMonitoring: false,
                statusMessage: '⏹ Остановлено удаленно через телефон'
              });
            }
          }
          if (!this.isMasterRunner) {
            if (serverStatus.module === 'store' && this.storeTask.isProcessing) this.stopStore(true);
            if (serverStatus.module === 'parser' && this.parserTask.isProcessing) this.stopParser(true);
          }
          return;
        }

        // Если мы НЕ исполняем задачу на этом устройстве (или задача исполняется автономно на сервере),
        // подтягиваем прогресс и логи в реальном времени!
        if (!this.isMasterRunner) {
          if (serverStatus.is_running) {
            if (serverStatus.module === 'store') {
              this.storeTask = {
                ...this.storeTask,
                isProcessing: true,
                isLiveMonitoring: serverStatus.is_live_monitoring,
                current: serverStatus.current,
                total: serverStatus.total,
                statusMessage: serverStatus.status_message,
                countdownSec: serverStatus.countdown_sec,
                donors: serverStatus.donor ? [serverStatus.donor] : this.storeTask.donors,
                targets: serverStatus.targets?.length ? serverStatus.targets : this.storeTask.targets,
                logs: Array.isArray(serverStatus.logs) ? serverStatus.logs : this.storeTask.logs,
              };
              this.notify();
            } else if (serverStatus.module === 'parser') {
              this.parserTask = {
                ...this.parserTask,
                isProcessing: true,
                isLiveMonitoring: serverStatus.is_live_monitoring,
                current: serverStatus.current,
                total: serverStatus.total,
                statusMessage: serverStatus.status_message,
                countdownSec: serverStatus.countdown_sec,
                donors: serverStatus.donor ? [serverStatus.donor] : this.parserTask.donors,
                targets: serverStatus.targets?.length ? serverStatus.targets : this.parserTask.targets,
                logs: Array.isArray(serverStatus.logs) ? serverStatus.logs : this.parserTask.logs,
              };
              this.notify();
            }
          } else if (this.storeTask.isProcessing || this.parserTask.isProcessing) {
            // Задача на сервере завершилась
            if (this.storeTask.isProcessing) {
              this.storeTask = {
                ...this.storeTask,
                isProcessing: false,
                isLiveMonitoring: Boolean(serverStatus.is_live_monitoring),
                current: serverStatus.current ?? this.storeTask.current,
                total: serverStatus.total ?? this.storeTask.total,
                countdownSec: 0,
                statusMessage: serverStatus.status_message || 'Завершено',
                logs: Array.isArray(serverStatus.logs) && serverStatus.logs.length > 0 ? serverStatus.logs : this.storeTask.logs,
              };
              this.notify();
            }
            if (this.parserTask.isProcessing) {
              this.parserTask = {
                ...this.parserTask,
                isProcessing: false,
                isLiveMonitoring: Boolean(serverStatus.is_live_monitoring),
                current: serverStatus.current ?? this.parserTask.current,
                total: serverStatus.total ?? this.parserTask.total,
                countdownSec: 0,
                statusMessage: serverStatus.status_message || 'Завершено',
                logs: Array.isArray(serverStatus.logs) && serverStatus.logs.length > 0 ? serverStatus.logs : this.parserTask.logs,
              };
              this.notify();
            }
          } else if (Array.isArray(serverStatus.logs) && serverStatus.logs.length > 0) {
            // Если пользователь зашёл на сайт уже ПОСЛЕ того как фоновая задача завершилась — показываем её итог!
            if (serverStatus.module === 'store' && this.storeTask.logs.length === 0) {
              this.storeTask = {
                ...this.storeTask,
                current: serverStatus.current,
                total: serverStatus.total,
                statusMessage: serverStatus.status_message,
                logs: serverStatus.logs,
              };
              this.notify();
            } else if (serverStatus.module === 'parser' && this.parserTask.logs.length === 0) {
              this.parserTask = {
                ...this.parserTask,
                current: serverStatus.current,
                total: serverStatus.total,
                statusMessage: serverStatus.status_message,
                logs: serverStatus.logs,
              };
              this.notify();
            }
          }
        }
      } catch {
        // Фоновая ошибка поллинга — не мешает работе
      }
    };
    pollOnce();
    this.pollIntervalId = setInterval(pollOnce, 1500);
  }
}

export const taskExecutionService = new TaskExecutionService();
