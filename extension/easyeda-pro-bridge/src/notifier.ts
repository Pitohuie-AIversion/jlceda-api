import { BridgeRuntimeDeps, NotifyLevel, getDefaultEda } from "./types";

export const BRIDGE_STATUS_TOAST_ID = "jlceda-bridge-status";

function toLogType(level: NotifyLevel): ESYS_LogType {
  if (level === "success" || level === "info") {
    return "info" as ESYS_LogType;
  }
  if (level === "warn") {
    return "warn" as ESYS_LogType;
  }
  return "error" as ESYS_LogType;
}

function formatDelaySeconds(delayMs: number): string {
  const sec = delayMs / 1000;
  return Number.isInteger(sec) ? String(sec) : sec.toFixed(1);
}

export class BridgeNotifier {
  private readonly getEda: () => EDA | undefined;

  constructor(deps: BridgeRuntimeDeps = {}) {
    this.getEda = deps.getEda ?? getDefaultEda;
  }

  log(message: string, level: NotifyLevel = "info"): void {
    console.log(`[jlceda Bridge][${level}] ${message}`);
    const api = this.getEda();
    try {
      api?.sys_Log?.add?.(`[jlceda Bridge] ${message}`, toLogType(level));
    } catch {
      // ignore log failures
    }
  }

  notify(
    message: string,
    level: NotifyLevel = "info",
    modalOnError = false,
    toastId?: string,
    timerOverride?: number,
  ): void {
    this.log(message, level);
    const api = this.getEda();
    const timer = timerOverride !== undefined ? timerOverride : level === "error" ? 6 : 4;
    const toastLevel = level as ESYS_ToastMessageType;

    let shown = false;
    if (typeof api?.sys_Message?.showToastMessage === "function") {
      try {
        if (toastId !== undefined) {
          api.sys_Message.showToastMessage(
            message,
            toastLevel,
            timer,
            undefined,
            undefined,
            undefined,
            toastId,
          );
        } else {
          api.sys_Message.showToastMessage(message, toastLevel, timer);
        }
        shown = true;
      } catch {
        // fall through to legacy API
      }
    }

    if (!shown && typeof api?.sys_ToastMessage?.showMessage === "function") {
      try {
        api.sys_ToastMessage.showMessage(message, toastLevel, timer);
        shown = true;
      } catch {
        // fall through to dialog API
      }
    }

    if (
      (!shown || modalOnError) &&
      typeof api?.sys_Dialog?.showInformationMessage === "function"
    ) {
      try {
        api.sys_Dialog.showInformationMessage(message, "jlceda Bridge");
      } catch {
        // nothing else to call
      }
    }
  }

  showInfoModal(content: string, title = "jlceda Bridge"): void {
    const api = this.getEda();
    if (typeof api?.sys_Dialog?.showInformationMessage === "function") {
      try {
        api.sys_Dialog.showInformationMessage(content, title);
        return;
      } catch {
        // fall back to toast
      }
    }
    this.notify(content, "info");
  }

  private closeStatusToast(): void {
    const api = this.getEda();
    if (typeof api?.sys_Message?.closeToastMessage === "function") {
      try {
        api.sys_Message.closeToastMessage(BRIDGE_STATUS_TOAST_ID);
      } catch {
        // ignore close errors on older runtimes
      }
    }
  }

  notifyConnected(baseUrl: string, methodCount: number): void {
    this.closeStatusToast();
    this.notify(
      `jlceda Bridge 已连接 (${baseUrl}, ${methodCount} methods)`,
      "success",
      false,
      BRIDGE_STATUS_TOAST_ID,
      3,
    );
  }

  notifyReconnecting(attempt: number, delayMs: number, errorMessage?: string): void {
    const secStr = formatDelaySeconds(delayMs);
    const msg = `jlceda Bridge 连接中断，将在 ${secStr}s 后第 ${attempt} 次重连...`;

    if (attempt === 1 || attempt === 3 || attempt % 5 === 0) {
      const detail = errorMessage ? ` (${errorMessage})` : "";
      this.log(`${msg}${detail}`, "warn");
    }

    const api = this.getEda();
    if (attempt === 1) {
      if (typeof api?.sys_Message?.showToastMessage === "function") {
        try {
          api.sys_Message.showToastMessage(
            msg,
            "warn" as ESYS_ToastMessageType,
            0,
            undefined,
            undefined,
            undefined,
            BRIDGE_STATUS_TOAST_ID,
          );
          return;
        } catch {
          // fall through
        }
      }
      if (typeof api?.sys_ToastMessage?.showMessage === "function") {
        try {
          api.sys_ToastMessage.showMessage(msg, "warn" as ESYS_ToastMessageType, 0);
        } catch {
          // ignore
        }
      }
      return;
    }

    if (typeof api?.sys_Message?.updateToastMessage === "function") {
      try {
        api.sys_Message.updateToastMessage(BRIDGE_STATUS_TOAST_ID, msg);
      } catch {
        // ignore update errors if toast was dismissed
      }
    }
  }

  notifyAuthError(detail?: string): void {
    this.closeStatusToast();
    const detailSuffix = detail ? ` [${detail}]` : "";
    this.log(`鉴权失败${detailSuffix}`, "error");

    const api = this.getEda();
    const msg =
      "jlceda Bridge 鉴权失败 (HTTP 401)：请通过菜单「Configure Bridge Token」配置令牌";
    if (typeof api?.sys_Message?.showToastMessage === "function") {
      try {
        api.sys_Message.showToastMessage(
          msg,
          "error" as ESYS_ToastMessageType,
          8,
          undefined,
          undefined,
          undefined,
          BRIDGE_STATUS_TOAST_ID,
        );
        return;
      } catch {
        // fall through
      }
    }
    if (typeof api?.sys_ToastMessage?.showMessage === "function") {
      try {
        api.sys_ToastMessage.showMessage(msg, "error" as ESYS_ToastMessageType, 8);
      } catch {
        // ignore
      }
    }
  }

  notifyDisconnected(reason = "jlceda Bridge 反向同步已停止"): void {
    this.closeStatusToast();
    this.notify(reason, "info", false, BRIDGE_STATUS_TOAST_ID, 3);
  }
}
