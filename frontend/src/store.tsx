import React, { createContext, useContext, useEffect, useState } from "react";
import * as api from "./api";

interface Context {
  operations: api.Operation[];
  operationError: string;
  operationOffset: number;
  nextOperationOffset?: number;
  setOperationOffset: (offset: number) => void;
  refreshOperations: () => void;
  capabilities?: api.Capabilities;
  identity?: api.PlatformIdentity;
  capabilityError: string;
  tokenPresent: boolean;
  tokenRevision: number;
  setToken: (token: string) => void;
  notify: (text: string) => void;
  toast: string;
}
const Context = createContext<Context>(null!);

export function Store({ children }: { children: React.ReactNode }) {
  const [operations, setOperations] = useState<api.Operation[]>([]),
    [operationError, setOperationError] = useState("");
  const [operationOffset, setOperationOffset] = useState(0),
    [nextOperationOffset, setNextOperationOffset] = useState<number>(),
    [revision, setRevision] = useState(0);
  const [capabilities, setCapabilities] = useState<api.Capabilities>(),
    [capabilityError, setCapabilityError] = useState("");
  const [identity, setIdentity] = useState<api.PlatformIdentity>();
  const [enteredToken, setTokenPresent] = useState(false),
    [tokenRevision, setTokenRevision] = useState(0),
    [toast, notify] = useState("");
  const tokenPresent = enteredToken || Boolean(identity) || Boolean(capabilities?.management && !capabilities.authorization_required);
  useEffect(() => {
    const controller = new AbortController();
    api
      .getCapabilities(controller.signal)
      .then(async (value) => {
        const verified = value.platform && (enteredToken || value.session_authenticated) ? await api.getIdentity(controller.signal) : undefined;
        if (!controller.signal.aborted) {
          setCapabilities(value);
          setIdentity(verified);
          setCapabilityError("");
        }
      })
      .catch((e) => {
        if (!controller.signal.aborted) {
          setCapabilities(undefined);
          setIdentity(undefined);
          setCapabilityError(
            e instanceof Error ? e.message : "无法查询控制台配置。",
          );
        }
      });
    return () => controller.abort();
  }, [tokenRevision, revision]);
  useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    if (!tokenPresent || !capabilities?.management) {
      setOperations([]);
      setOperationError("");
      return () => controller.abort();
    }
    async function load() {
      try {
        const page = await api.listOperations(
          operationOffset,
          20,
          controller.signal,
        );
        if (!controller.signal.aborted) {
          setOperations(page.operations);
          setNextOperationOffset(page.next_offset);
          setOperationError("");
        }
      } catch (e) {
        if (!controller.signal.aborted)
          setOperationError(
            e instanceof Error ? e.message : "操作记录读取失败。",
          );
      }
      if (!controller.signal.aborted) timer = setTimeout(load, 3000);
    }
    void load();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [
    operationOffset,
    tokenPresent,
    tokenRevision,
    capabilities?.management,
    revision,
  ]);
  useEffect(() => {
    if (!toast) return;
    const timer = setTimeout(() => notify(""), 4200);
    return () => clearTimeout(timer);
  }, [toast]);
  return (
    <Context.Provider
      value={{
        operations,
        operationError,
        operationOffset,
        nextOperationOffset,
        setOperationOffset,
        refreshOperations: () => setRevision((v) => v + 1),
        capabilities,
        identity,
        capabilityError,
        tokenPresent,
        tokenRevision,
        setToken: (value) => {
          api.setManagementToken(value);
          setCapabilities(undefined);
          setIdentity(undefined);
          setOperations([]);
          setTokenPresent(Boolean(value.trim()));
          setTokenRevision((v) => v + 1);
        },
        notify,
        toast,
      }}
    >
      {children}
    </Context.Provider>
  );
}
export const useStore = () => useContext(Context);
