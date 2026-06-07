"""
Explicit browser stealth helpers for Playwright persistent Chrome contexts.

This module centralizes the launch-time and runtime patches that are applied to
all account-bound browser sessions. The goal is to keep the behavior explicit,
testable, and consistently wired into every persistent context launch path.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Any

from playwright.async_api import BrowserContext


STEALTH_ENABLE_ENV = "INSTA_CLI_BROWSER_STEALTH"
UNSUPPORTED_CHROME_FLAGS_ENV = "INSTA_CLI_ALLOW_UNSUPPORTED_CHROME_FLAGS"
AUTOMATION_CONTROLLED_FLAG = "--disable-blink-features=AutomationControlled"
UNSUPPORTED_CHROME_LAUNCH_ARG_MARKERS = ("AutomationControlled",)
STEALTH_LAUNCH_ARGS: tuple[str, ...] = ()
STEALTH_IGNORE_DEFAULT_ARGS = ("--enable-automation",)
DEFAULT_HARDWARE_CONCURRENCY = 8
DEFAULT_DEVICE_MEMORY_GB = 8
DEFAULT_PLATFORM = "Win32"
DEFAULT_VENDOR = "Google Inc."
DEFAULT_WEBGL_VENDOR = "Google Inc. (Intel)"
DEFAULT_WEBGL_RENDERER = "ANGLE (Intel, Intel(R) UHD Graphics Direct3D11 vs_5_0 ps_5_0, D3D11)"
DEFAULT_WEBRTC_SPOOF_IPV4 = "127.0.0.1"
DEFAULT_WEBRTC_SPOOF_IPV6 = "::1"
DEFAULT_CHROME_RUNTIME_EXTENSION_ID = "aapnijgdinlhnhlmodcfapnahmbfebeb"
DEFAULT_CHROME_RUNTIME_VERSION = "120.0.0.0"
DEFAULT_CHROME_RUNTIME_MANIFEST_VERSION = 2


@dataclass(frozen=True)
class BrowserStealthProfile:
    enabled: bool
    init_script: str = ""
    launch_args: tuple[str, ...] = ()
    ignore_default_args: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)


def stealth_is_enabled() -> bool:
    raw = str(os.getenv(STEALTH_ENABLE_ENV, "1")).strip().lower()
    return raw not in {"0", "false", "no", "off"}


def unsupported_chrome_flags_are_enabled() -> bool:
    raw = str(os.getenv(UNSUPPORTED_CHROME_FLAGS_ENV, "0")).strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _build_launch_args() -> tuple[str, ...]:
    if not unsupported_chrome_flags_are_enabled():
        return STEALTH_LAUNCH_ARGS
    return (*STEALTH_LAUNCH_ARGS, AUTOMATION_CONTROLLED_FLAG)


def _is_unsupported_chrome_launch_arg(argument: str) -> bool:
    normalized = str(argument or "").strip()
    if not normalized.startswith("--disable-blink-features="):
        return False
    return any(marker in normalized for marker in UNSUPPORTED_CHROME_LAUNCH_ARG_MARKERS)


def sanitize_chrome_launch_args(args: list[str]) -> list[str]:
    if unsupported_chrome_flags_are_enabled():
        return args
    return [argument for argument in args if not _is_unsupported_chrome_launch_arg(argument)]


def _build_languages(locale: str) -> list[str]:
    primary = str(locale or "").strip().replace("_", "-")
    if not primary:
        return ["en-US", "en"]

    parts = [segment for segment in primary.split("-") if segment]
    base_language = parts[0].lower() if parts else primary.lower()

    languages: list[str] = []
    for candidate in (primary, base_language, "en-US", "en"):
        normalized = str(candidate).strip()
        if normalized and normalized not in languages:
            languages.append(normalized)
    return languages


def _extract_chrome_version(user_agent: str) -> str:
    match = re.search(r"Chrome/([\d.]+)", str(user_agent or ""))
    if match:
        return match.group(1)
    return DEFAULT_CHROME_RUNTIME_VERSION


def _build_chrome_runtime_payload(user_agent: str) -> dict[str, Any]:
    chrome_version = _extract_chrome_version(user_agent)
    return {
        "extensionId": DEFAULT_CHROME_RUNTIME_EXTENSION_ID,
        "manifest": {
            "name": "Google Chrome",
            "version": chrome_version,
            "manifest_version": DEFAULT_CHROME_RUNTIME_MANIFEST_VERSION,
        },
        "platformArch": {
            "ARM": "arm",
            "ARM64": "arm64",
            "MIPS": "mips",
            "MIPS64": "mips64",
            "X86_32": "x86-32",
            "X86_64": "x86-64",
        },
        "platformNaclArch": {
            "ARM": "arm",
            "MIPS": "mips",
            "MIPS64": "mips64",
            "MIPS64EL": "mips64el",
            "MIPSEL": "mipsel",
            "X86_32": "x86-32",
            "X86_64": "x86-64",
        },
        "platformOs": {
            "ANDROID": "android",
            "CROS": "cros",
            "LINUX": "linux",
            "MAC": "mac",
            "OPENBSD": "openbsd",
            "WIN": "win",
        },
        "requestUpdateCheckStatus": {
            "NO_UPDATE": "no_update",
            "THROTTLED": "throttled",
            "UPDATE_AVAILABLE": "update_available",
        },
        "onInstalledReason": {
            "CHROME_UPDATE": "chrome_update",
            "INSTALL": "install",
            "SHARED_MODULE_UPDATE": "shared_module_update",
            "UPDATE": "update",
        },
        "onRestartRequiredReason": {
            "APP_UPDATE": "app_update",
            "OS_UPDATE": "os_update",
            "PERIODIC": "periodic",
        },
    }


def _build_stealth_payload(*, locale: str, user_agent: str) -> dict[str, Any]:
    languages = _build_languages(locale)
    chrome_version = _extract_chrome_version(user_agent)
    chrome_major_version = chrome_version.split(".", 1)[0] if chrome_version else "123"
    return {
        "languages": languages,
        "platform": DEFAULT_PLATFORM,
        "vendor": DEFAULT_VENDOR,
        "hardwareConcurrency": DEFAULT_HARDWARE_CONCURRENCY,
        "deviceMemory": DEFAULT_DEVICE_MEMORY_GB,
        "maxTouchPoints": 0,
        "pdfViewerEnabled": True,
        "userAgent": str(user_agent or "").strip(),
        "webglVendor": DEFAULT_WEBGL_VENDOR,
        "webglRenderer": DEFAULT_WEBGL_RENDERER,
        "notificationState": "default",
        "chromeMajorVersion": chrome_major_version,
        "chromeFullVersion": chrome_version,
    }


def _build_webrtc_payload() -> dict[str, str]:
    return {
        "spoofIpv4": DEFAULT_WEBRTC_SPOOF_IPV4,
        "spoofIpv6": DEFAULT_WEBRTC_SPOOF_IPV6,
    }


def _build_init_script(*, locale: str, user_agent: str) -> str:
    payload = _build_stealth_payload(locale=locale, user_agent=user_agent)
    chrome_runtime_payload = _build_chrome_runtime_payload(user_agent)
    webrtc_payload = _build_webrtc_payload()
    script = """
(() => {
  const payload = __STEALTH_PAYLOAD__;
  const chromeRuntimePayload = __CHROME_RUNTIME_PAYLOAD__;
  const webrtcPayload = __WEBRTC_PAYLOAD__;
  const navigatorProto = Object.getPrototypeOf(navigator);
  const defineGetter = (target, propertyName, value) => {
    if (!target) {
      return;
    }
    try {
      Object.defineProperty(target, propertyName, {
        get: () => value,
        configurable: true,
      });
    } catch (error) {
    }
  };
  const defineValue = (target, propertyName, value) => {
    if (!target) {
      return;
    }
    try {
      Object.defineProperty(target, propertyName, {
        value,
        configurable: true,
        enumerable: false,
        writable: false,
      });
    } catch (error) {
      try {
        target[propertyName] = value;
      } catch (assignmentError) {
      }
    }
  };
  const cloneWithOverrides = (source, overrides) => {
    if (!source || typeof source !== "object") {
      return source;
    }
    const clone = Object.create(Object.getPrototypeOf(source) || Object.prototype);
    for (const key of Reflect.ownKeys(source)) {
      try {
        const descriptor = Object.getOwnPropertyDescriptor(source, key);
        if (descriptor) {
          Object.defineProperty(clone, key, descriptor);
        }
      } catch (error) {
      }
    }
    for (const [key, value] of Object.entries(overrides)) {
      defineValue(clone, key, value);
    }
    return clone;
  };
  const buildArrayLike = (items, keyName = "name") => {
    const arrayLike = [];
    items.forEach((item, index) => {
      arrayLike[index] = item;
      const itemKey = item && item[keyName];
      if (itemKey) {
        arrayLike[itemKey] = item;
      }
    });
    defineValue(arrayLike, "item", (index) => arrayLike[index] || null);
    defineValue(arrayLike, "namedItem", (name) => arrayLike[name] || null);
    return arrayLike;
  };
  const mimeTypeDescriptor = {
    type: "application/pdf",
    suffixes: "pdf",
    description: "Portable Document Format",
  };
  const plugins = buildArrayLike([
    { name: "PDF Viewer", filename: "internal-pdf-viewer", description: "Portable Document Format" },
    { name: "Chrome PDF Viewer", filename: "internal-pdf-viewer", description: "Portable Document Format" },
    { name: "Chromium PDF Viewer", filename: "internal-pdf-viewer", description: "Portable Document Format" },
  ]);
  const mimeTypes = buildArrayLike(
    plugins.map((plugin) => {
      const mimeType = {
        ...mimeTypeDescriptor,
        enabledPlugin: plugin,
        name: mimeTypeDescriptor.type,
      };
      plugin[0] = mimeType;
      defineValue(plugin, "length", 1);
      defineValue(plugin, "item", (index) => (index === 0 ? mimeType : null));
      defineValue(plugin, "namedItem", (name) => (name === mimeType.type ? mimeType : null));
      return mimeType;
    }),
    "type"
  );

  defineGetter(navigatorProto, "webdriver", undefined);
  defineGetter(navigatorProto, "languages", payload.languages);
  defineGetter(navigatorProto, "language", payload.languages[0] || "en-US");
  defineGetter(navigatorProto, "platform", payload.platform);
  defineGetter(navigatorProto, "vendor", payload.vendor);
  defineGetter(navigatorProto, "hardwareConcurrency", payload.hardwareConcurrency);
  defineGetter(navigatorProto, "deviceMemory", payload.deviceMemory);
  defineGetter(navigatorProto, "maxTouchPoints", payload.maxTouchPoints);
  defineGetter(navigatorProto, "pdfViewerEnabled", payload.pdfViewerEnabled);
  defineGetter(navigatorProto, "plugins", plugins);
  defineGetter(navigatorProto, "mimeTypes", mimeTypes);

  if (payload.userAgent) {
    defineGetter(navigatorProto, "userAgent", payload.userAgent);
  }

  defineGetter(navigatorProto, "userAgentData", {
    brands: [
      { brand: "Chromium", version: payload.chromeMajorVersion },
      { brand: "Google Chrome", version: payload.chromeMajorVersion },
      { brand: "Not.A/Brand", version: "24" },
    ],
    mobile: false,
    platform: "Windows",
    getHighEntropyValues: async (requestedHints) => {
      const response = {
        architecture: "x86",
        bitness: "64",
        mobile: false,
        model: "",
        platform: "Windows",
        platformVersion: "10.0.0",
        uaFullVersion: payload.chromeFullVersion,
        fullVersionList: [
          { brand: "Chromium", version: payload.chromeFullVersion },
          { brand: "Google Chrome", version: payload.chromeFullVersion },
          { brand: "Not.A/Brand", version: "24.0.0.0" },
        ],
      };
      if (!Array.isArray(requestedHints)) {
        return response;
      }
      return Object.fromEntries(
        requestedHints
          .filter((hint) => Object.prototype.hasOwnProperty.call(response, hint))
          .map((hint) => [hint, response[hint]])
      );
    },
    toJSON: () => ({
      brands: [
        { brand: "Chromium", version: payload.chromeMajorVersion },
        { brand: "Google Chrome", version: payload.chromeMajorVersion },
        { brand: "Not.A/Brand", version: "24" },
      ],
      mobile: false,
      platform: "Windows",
    }),
  });

  const ensureWindowChrome = () => {
    if (!window.chrome || typeof window.chrome !== "object") {
      Object.defineProperty(window, "chrome", {
        value: {},
        configurable: true,
      });
    }
    return window.chrome;
  };
  const buildChromeEvent = () => ({
    addListener: () => undefined,
    removeListener: () => undefined,
    hasListener: () => false,
    hasListeners: () => false,
    addRules: () => undefined,
    getRules: (_filter, callback) => {
      if (typeof callback === "function") {
        callback([]);
      }
    },
    removeRules: (_ruleIdentifiers, callback) => {
      if (typeof callback === "function") {
        callback();
      }
    },
  });
  const createChromeRuntime = () => {
    const noop = () => undefined;
    class OnConnectEvent {}
    class OnMessageEvent {}
    const runtime = {
      id: chromeRuntimePayload.extensionId,
      OnInstalledReason: chromeRuntimePayload.onInstalledReason,
      OnRestartRequiredReason: chromeRuntimePayload.onRestartRequiredReason,
      PlatformArch: chromeRuntimePayload.platformArch,
      PlatformNaclArch: chromeRuntimePayload.platformNaclArch,
      PlatformOs: chromeRuntimePayload.platformOs,
      RequestUpdateCheckStatus: chromeRuntimePayload.requestUpdateCheckStatus,
      OnConnectEvent,
      OnMessageEvent,
      lastError: undefined,
      onConnect: buildChromeEvent(),
      onConnectExternal: buildChromeEvent(),
      onInstalled: buildChromeEvent(),
      onMessage: buildChromeEvent(),
      onMessageExternal: buildChromeEvent(),
      onRestartRequired: buildChromeEvent(),
      onStartup: buildChromeEvent(),
      onSuspend: buildChromeEvent(),
      onSuspendCanceled: buildChromeEvent(),
      connect: () => ({
        name: "",
        disconnect: noop,
        onDisconnect: buildChromeEvent(),
        onMessage: buildChromeEvent(),
        postMessage: noop,
        sender: undefined,
      }),
      getManifest: () => ({ ...chromeRuntimePayload.manifest }),
      getPlatformInfo: (callback) => {
        const response = {
          arch: chromeRuntimePayload.platformArch.X86_64,
          nacl_arch: chromeRuntimePayload.platformNaclArch.X86_64,
          os: chromeRuntimePayload.platformOs.WIN,
        };
        if (typeof callback === "function") {
          callback(response);
        }
        return Promise.resolve(response);
      },
      getURL: (path = "") => {
        const normalizedPath = String(path || "").replace(/^\\/+/, "");
        return "chrome-extension://" + chromeRuntimePayload.extensionId + "/" + normalizedPath;
      },
      sendMessage: (...args) => {
        const callback = args.find((arg) => typeof arg === "function");
        if (typeof callback === "function") {
          callback();
        }
      },
    };
    return runtime;
  };

  const chromeObject = ensureWindowChrome();
  const runtimeLooksComplete =
    chromeObject.runtime &&
    typeof chromeObject.runtime === "object" &&
    typeof chromeObject.runtime.sendMessage === "function" &&
    typeof chromeObject.runtime.connect === "function" &&
    typeof chromeObject.runtime.getManifest === "function" &&
    typeof chromeObject.runtime.getURL === "function";
  if (!runtimeLooksComplete) {
    chromeObject.runtime = createChromeRuntime();
  }
  if (!chromeObject.app) {
    chromeObject.app = {
      InstallState: {
        DISABLED: "disabled",
        INSTALLED: "installed",
        NOT_INSTALLED: "not_installed",
      },
      RunningState: {
        CANNOT_RUN: "cannot_run",
        READY_TO_RUN: "ready_to_run",
        RUNNING: "running",
      },
      getDetails: () => null,
      getIsInstalled: () => false,
      installState: () => "not_installed",
      isInstalled: false,
      runningState: () => "cannot_run",
    };
  }

  if (navigator.permissions && typeof navigator.permissions.query === "function") {
    const originalQuery = navigator.permissions.query.bind(navigator.permissions);
    navigator.permissions.query = (parameters) => {
      if (parameters && parameters.name === "notifications") {
        return Promise.resolve({ state: payload.notificationState });
      }
      return originalQuery(parameters);
    };
  }

  const patchWebGL = (contextType) => {
    if (!contextType || !contextType.prototype || typeof contextType.prototype.getParameter !== "function") {
      return;
    }
    const originalGetParameter = contextType.prototype.getParameter;
    contextType.prototype.getParameter = function(parameter) {
      if (parameter === 37445) {
        return payload.webglVendor;
      }
      if (parameter === 37446) {
        return payload.webglRenderer;
      }
      return originalGetParameter.apply(this, arguments);
    };
  };

  patchWebGL(window.WebGLRenderingContext);
  patchWebGL(window.WebGL2RenderingContext);

  if (!window.outerWidth || !window.outerHeight) {
    Object.defineProperty(window, "outerWidth", {
      get: () => window.innerWidth,
      configurable: true,
    });
    Object.defineProperty(window, "outerHeight", {
      get: () => window.innerHeight,
      configurable: true,
    });
  }

  const OriginalRTCPeerConnection = window.RTCPeerConnection || window.webkitRTCPeerConnection;
  if (typeof OriginalRTCPeerConnection === "function") {
    const ipv4Pattern = /\\b(?:\\d{1,3}\\.){3}\\d{1,3}\\b/g;
    const ipv6Pattern = /\\b(?:[0-9a-fA-F]{1,4}:){2,7}[0-9a-fA-F]{1,4}\\b/g;
    const sanitizeText = (value) => {
      if (typeof value !== "string" || !value) {
        return value;
      }
      return value
        .replace(ipv4Pattern, webrtcPayload.spoofIpv4)
        .replace(ipv6Pattern, webrtcPayload.spoofIpv6);
    };
    const sanitizeSessionDescription = (description) => {
      if (!description || typeof description.sdp !== "string") {
        return description;
      }
      const sanitizedSdp = sanitizeText(description.sdp);
      if (sanitizedSdp === description.sdp) {
        return description;
      }
      return cloneWithOverrides(description, { sdp: sanitizedSdp });
    };
    const sanitizeIceCandidate = (candidate) => {
      if (!candidate || typeof candidate !== "object") {
        return candidate;
      }
      const sanitizedCandidate = typeof candidate.candidate === "string" ? sanitizeText(candidate.candidate) : candidate.candidate;
      const sanitizedAddress = typeof candidate.address === "string" ? sanitizeText(candidate.address) : candidate.address;
      if (sanitizedCandidate === candidate.candidate && sanitizedAddress === candidate.address) {
        return candidate;
      }
      return cloneWithOverrides(candidate, {
        candidate: sanitizedCandidate,
        address: sanitizedAddress,
      });
    };
    const sanitizeIceCandidateEvent = (event) => {
      if (!event || !event.candidate) {
        return event;
      }
      const sanitizedCandidate = sanitizeIceCandidate(event.candidate);
      if (sanitizedCandidate === event.candidate) {
        return event;
      }
      return cloneWithOverrides(event, {
        candidate: sanitizedCandidate,
      });
    };
    const wrapPromiseResult = async (resultPromise, sanitizer) => sanitizer(await resultPromise);
    const wrappedIceCandidateHandlers = new WeakMap();
    const wrapIceCandidateHandler = (handler) => {
      if (typeof handler !== "function") {
        return handler;
      }
      if (wrappedIceCandidateHandlers.has(handler)) {
        return wrappedIceCandidateHandlers.get(handler);
      }
      const wrappedHandler = function(event) {
        return handler.call(this, sanitizeIceCandidateEvent(event));
      };
      wrappedIceCandidateHandlers.set(handler, wrappedHandler);
      return wrappedHandler;
    };

    const PatchedRTCPeerConnection = function(...args) {
      const pc = new OriginalRTCPeerConnection(...args);

      if (typeof pc.createOffer === "function") {
        const originalCreateOffer = pc.createOffer.bind(pc);
        pc.createOffer = (...offerArgs) => wrapPromiseResult(originalCreateOffer(...offerArgs), sanitizeSessionDescription);
      }
      if (typeof pc.createAnswer === "function") {
        const originalCreateAnswer = pc.createAnswer.bind(pc);
        pc.createAnswer = (...answerArgs) => wrapPromiseResult(originalCreateAnswer(...answerArgs), sanitizeSessionDescription);
      }
      if (typeof pc.setLocalDescription === "function") {
        const originalSetLocalDescription = pc.setLocalDescription.bind(pc);
        pc.setLocalDescription = (description) => originalSetLocalDescription(sanitizeSessionDescription(description));
      }

      const originalAddEventListener = typeof pc.addEventListener === "function" ? pc.addEventListener.bind(pc) : null;
      const originalRemoveEventListener = typeof pc.removeEventListener === "function" ? pc.removeEventListener.bind(pc) : null;
      if (originalAddEventListener) {
        pc.addEventListener = (type, listener, options) => {
          if (type === "icecandidate") {
            return originalAddEventListener(type, wrapIceCandidateHandler(listener), options);
          }
          return originalAddEventListener(type, listener, options);
        };
        if (originalRemoveEventListener) {
          pc.removeEventListener = (type, listener, options) => {
            if (type === "icecandidate") {
              return originalRemoveEventListener(type, wrapIceCandidateHandler(listener), options);
            }
            return originalRemoveEventListener(type, listener, options);
          };
        }
      }

      const descriptor = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(pc), "onicecandidate");
      if (!descriptor || descriptor.configurable) {
        let onIceCandidateHandler = null;
        let wrappedOnIceCandidateHandler = null;
        Object.defineProperty(pc, "onicecandidate", {
          configurable: true,
          enumerable: true,
          get() {
            return onIceCandidateHandler;
          },
          set(handler) {
            if (originalRemoveEventListener && wrappedOnIceCandidateHandler) {
              originalRemoveEventListener("icecandidate", wrappedOnIceCandidateHandler);
            }
            onIceCandidateHandler = typeof handler === "function" ? handler : null;
            wrappedOnIceCandidateHandler = onIceCandidateHandler
              ? wrapIceCandidateHandler(onIceCandidateHandler)
              : null;
            if (originalAddEventListener && wrappedOnIceCandidateHandler) {
              originalAddEventListener("icecandidate", wrappedOnIceCandidateHandler);
            }
          },
        });
      }
      return pc;
    };

    PatchedRTCPeerConnection.prototype = OriginalRTCPeerConnection.prototype;
    Object.setPrototypeOf(PatchedRTCPeerConnection, OriginalRTCPeerConnection);
    defineValue(PatchedRTCPeerConnection, "name", "RTCPeerConnection");
    window.RTCPeerConnection = PatchedRTCPeerConnection;
    if (window.webkitRTCPeerConnection) {
      window.webkitRTCPeerConnection = PatchedRTCPeerConnection;
    }
  }
})();
""".strip()
    return (
        script.replace(
            "__STEALTH_PAYLOAD__",
            json.dumps(payload, ensure_ascii=True, separators=(",", ":")),
        )
        .replace(
            "__CHROME_RUNTIME_PAYLOAD__",
            json.dumps(chrome_runtime_payload, ensure_ascii=True, separators=(",", ":")),
        )
        .replace(
            "__WEBRTC_PAYLOAD__",
            json.dumps(webrtc_payload, ensure_ascii=True, separators=(",", ":")),
        )
    )


def build_browser_stealth_profile(*, locale: str = "", user_agent: str = "") -> BrowserStealthProfile:
    if not stealth_is_enabled():
        return BrowserStealthProfile(enabled=False)

    languages = _build_languages(locale)
    launch_args = _build_launch_args()
    chrome_runtime_payload = _build_chrome_runtime_payload(user_agent)
    webrtc_payload = _build_webrtc_payload()
    return BrowserStealthProfile(
        enabled=True,
        init_script=_build_init_script(locale=locale, user_agent=user_agent),
        launch_args=launch_args,
        ignore_default_args=STEALTH_IGNORE_DEFAULT_ARGS,
        metadata={
            "languages": languages,
            "platform": DEFAULT_PLATFORM,
            "vendor": DEFAULT_VENDOR,
            "webgl_vendor": DEFAULT_WEBGL_VENDOR,
            "webgl_renderer": DEFAULT_WEBGL_RENDERER,
            "chrome_runtime_extension_id": chrome_runtime_payload["extensionId"],
            "chrome_runtime_manifest": chrome_runtime_payload["manifest"],
            "webrtc_spoof_ipv4": webrtc_payload["spoofIpv4"],
            "webrtc_spoof_ipv6": webrtc_payload["spoofIpv6"],
            "unsupported_chrome_flags_enabled": unsupported_chrome_flags_are_enabled(),
        },
    )


def apply_stealth_launch_overrides(
    launch_config: dict[str, Any],
    stealth_profile: BrowserStealthProfile,
) -> dict[str, Any]:
    merged = dict(launch_config)

    merged_args = list(merged.get("args") or [])
    for argument in stealth_profile.launch_args:
        if argument not in merged_args:
            merged_args.append(argument)
    merged_args = sanitize_chrome_launch_args(merged_args)
    merged["args"] = merged_args

    ignored_args = list(merged.get("ignore_default_args") or [])
    for argument in stealth_profile.ignore_default_args:
        if argument not in ignored_args:
            ignored_args.append(argument)
    merged["ignore_default_args"] = ignored_args
    return merged


async def apply_stealth_to_context(
    context: BrowserContext,
    stealth_profile: BrowserStealthProfile,
) -> None:
    if not stealth_profile.enabled or not stealth_profile.init_script:
        return
    await context.add_init_script(script=stealth_profile.init_script)
