import React, { createContext, useContext, useEffect, useState } from "react";
import {
  makeConfig,
  Run,
  ResourcePublication,
  Training,
  Worker,
  Operation,
  initialRuns,
  initialTraining,
  initialWorkers,
  legacyResource,
  resourceKey,
  uid,
} from "./domain";
interface State {
  runs: Run[];
  training: Training[];
  workers: Worker[];
  operations: Operation[];
  publications: ResourcePublication[];
}
interface Context extends State {
  setPublications: React.Dispatch<React.SetStateAction<ResourcePublication[]>>;
  setRuns: React.Dispatch<React.SetStateAction<Run[]>>;
  setTraining: React.Dispatch<React.SetStateAction<Training[]>>;
  setWorkers: React.Dispatch<React.SetStateAction<Worker[]>>;
  operate: (
    title: string,
    steps: string[],
    detail?: string,
    done?: () => void,
    fail?: boolean,
  ) => string;
  notify: (text: string) => void;
  toast: string;
  reset: () => void;
}
const C = createContext<Context>(null!);
const key = "uenv-console-preview-v2.1";
function load(): State {
  try {
    const v = JSON.parse(localStorage.getItem(key) || "null");
    if (v?.runs && v?.training && v?.workers)
      return {
        ...v,
        workers: v.workers.map(
          (
            w: Omit<Worker, "components"> & {
              components: (string | Worker["components"][number])[];
            },
          ) => {
            const components = w.components.map((item) =>
              typeof item === "string"
                ? legacyResource(item, v.publications || [])
                : item,
            );
            return {
              ...w,
              components: [
                ...new Map(
                  components.map((item) => [resourceKey(item), item]),
                ).values(),
              ],
            };
          },
        ),
        training: v.training.map((t: Training) => ({
          ...t,
          runConfig:
            t.runConfig ||
            structuredClone(
              v.runs.find((r: Run) => t.runIds.includes(r.id))?.config ||
                makeConfig(t.dataset, "training", v.publications || []),
            ),
        })),
        publications: v.publications || [],
        operations: (v.operations || []).map((o: Operation) =>
          o.status === "running"
            ? {
                ...o,
                status: "failed",
                detail: "预览页面已重载；此演示操作已中断，可重新发起。",
              }
            : o,
        ),
      };
  } catch {}
  return {
    runs: initialRuns,
    training: initialTraining,
    workers: initialWorkers,
    operations: [],
    publications: [],
  };
}
export function Store({ children }: { children: React.ReactNode }) {
  const [initial] = useState(load);
  const [runs, setRuns] = useState(initial.runs),
    [publications, setPublications] = useState(initial.publications),
    [training, setTraining] = useState(initial.training),
    [workers, setWorkers] = useState(initial.workers),
    [operations, setOperations] = useState(initial.operations),
    [toast, setToast] = useState("");
  useEffect(() => {
    try {
      localStorage.setItem(
        key,
        JSON.stringify({ runs, training, workers, operations, publications }),
      );
    } catch {}
  }, [runs, training, workers, operations, publications]);
  useEffect(() => {
    if (toast) {
      const t = setTimeout(() => setToast(""), 4200);
      return () => clearTimeout(t);
    }
  }, [toast]);
  const operate: Context["operate"] = (
    title,
    steps,
    detail = "",
    done,
    fail = false,
  ) => {
    const id = uid("op");
    setOperations((v) => [
      {
        id,
        title,
        steps,
        at: 0,
        status: "running",
        created: new Date().toLocaleTimeString("zh-CN"),
        detail,
      },
      ...v,
    ]);
    let at = 0;
    const timer = setInterval(() => {
      at++;
      const finished = at >= steps.length;
      setOperations((v) =>
        v.map((o) =>
          o.id === id
            ? {
                ...o,
                at: Math.min(at, steps.length),
                status: finished ? (fail ? "failed" : "success") : "running",
              }
            : o,
        ),
      );
      if (finished) {
        clearInterval(timer);
        if (!fail) done?.();
        setToast(`${title}：${fail ? "演示失败，请查看操作记录" : "演示完成"}`);
      }
    }, 650);
    return id;
  };
  return (
    <C.Provider
      value={{
        runs,
        setRuns,
        publications,
        setPublications,
        training,
        setTraining,
        workers,
        setWorkers,
        operations,
        operate,
        notify: setToast,
        toast,
        reset: () => {
          localStorage.removeItem(key);
          localStorage.removeItem("uenv-run-draft");
          location.hash = "/runs";
          location.reload();
        },
      }}
    >
      {children}
    </C.Provider>
  );
}
export const useStore = () => useContext(C);
