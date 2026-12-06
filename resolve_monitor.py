import logging
import os
import sys

import psutil

from i18n import t as _t, tl as _tl  # Texts in the chosen language (lang/<code>.json)


class ResolveMonitor:
    def __init__(self):
        self._was_rendering = False
        self._last_project = ""
        self._dvr_checked = False
        self._dvr_module = None

    @staticmethod
    def default_state() -> dict:
        return {
            "online": False,
            "api_connected": False,
            "project": "",
            "page": "",
            "rendering": False,
            "percent": 0,
            "eta_str": "",
            "vram_mb": 0,
            "vram_gpus": [],
            "pids": [],
        }

    def _find_processes(self) -> list[dict]:
        my_uid = os.getuid()
        procs = []
        for proc in psutil.process_iter(["pid", "name", "uids"]):
            try:
                uids = proc.info.get("uids")
                if uids and uids.real != my_uid:
                    continue
                name = (proc.info.get("name") or "").lower()
                if name.endswith(".py"):
                    continue
                is_resolve = name in ("resolve", "resolve.bin", "davinci resolve")
                if not is_resolve:
                    cmd = proc.cmdline() or []
                    if cmd and os.path.basename(cmd[0]).lower() == "resolve":
                        is_resolve = True
                if is_resolve:
                    procs.append({"pid": proc.info["pid"], "name": proc.info.get("name") or "resolve"})
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return procs

    def _get_dvr_module(self):
        if self._dvr_module is not None:
            return self._dvr_module
        if self._dvr_checked:
            return None
        self._dvr_checked = True

        api_dir = os.getenv("RESOLVE_SCRIPT_API", "/opt/resolve/Developer/Scripting").strip()
        modules_dir = os.path.join(api_dir, "Modules")
        if os.path.isdir(modules_dir) and modules_dir not in sys.path:
            sys.path.append(modules_dir)

        if not os.getenv("RESOLVE_SCRIPT_LIB"):
            for cand in (
                "/opt/resolve/libs/Fusion/fusionscript.so",
                "/opt/resolve/Developer/Scripting/Modules/fusionscript.so",
            ):
                if os.path.isfile(cand):
                    os.environ["RESOLVE_SCRIPT_LIB"] = cand
                    break

        try:
            import DaVinciResolveScript as dvr
            self._dvr_module = dvr
        except Exception as e:
            logging.debug(_tl("log.rm.davinciresolvescript_non_charge_e", e=e))
            self._dvr_module = None
        return self._dvr_module

    def _connect_resolve(self):
        dvr = self._get_dvr_module()
        if dvr is None:
            return None
        try:
            return dvr.scriptapp("Resolve")
        except Exception:
            return None

    @staticmethod
    def _format_eta_ms(ms) -> str:
        try:
            sec = int(round(float(ms) / 1000.0))
        except (TypeError, ValueError):
            return ""
        if sec <= 0:
            return ""
        if sec < 60:
            return f"{sec}s"
        m, s = divmod(sec, 60)
        if m < 60:
            return f"{m}m{s:02d}s"
        h, m = divmod(m, 60)
        return f"{h}h{m:02d}m"

    def poll(self, gpus: list[dict]) -> tuple[dict, str | None]:
        procs = self._find_processes()
        if not procs:
            finished_proj = self._last_project if self._was_rendering else None
            self._was_rendering = False
            self._last_project = ""
            return self.default_state(), finished_proj

        pids = {p["pid"] for p in procs}
        vram_gpus = []
        total_vram_mb = 0
        for g in gpus or []:
            g_mb = 0
            for gp in g.get("processes") or []:
                if gp.get("pid") in pids and gp.get("vram_mb"):
                    g_mb += int(gp["vram_mb"])
            if g_mb > 0:
                total_vram_mb += g_mb
                vram_gpus.append({"id": g.get("id"), "name": g.get("name", ""), "vram_mb": g_mb})

        state = self.default_state()
        state.update(
            {
                "online": True,
                "vram_mb": total_vram_mb,
                "vram_gpus": vram_gpus,
                "pids": sorted(pids),
            }
        )

        resolve_obj = self._connect_resolve()
        completed_proj = None
        if resolve_obj is not None:
            try:
                state["api_connected"] = True
                state["page"] = str(resolve_obj.GetCurrentPage() or "").lower()
                pm = resolve_obj.GetProjectManager()
                proj = pm.GetCurrentProject() if pm else None
                if proj:
                    pname = str(proj.GetName() or "")
                    state["project"] = pname
                    self._last_project = pname
                    is_rendering = bool(proj.IsRenderingInProgress())
                    state["rendering"] = is_rendering
                    if is_rendering:
                        for job in proj.GetRenderJobList() or []:
                            jid = job.get("JobId")
                            if not jid:
                                continue
                            st = proj.GetRenderJobStatus(jid) or {}
                            if str(st.get("JobStatus") or "").lower() in ("rendering", "preparing"):
                                pct = st.get("CompletionPercentage")
                                if pct is not None:
                                    state["percent"] = int(min(100, max(0, round(float(pct)))))
                                state["eta_str"] = self._format_eta_ms(st.get("EstimatedTimeRemainingInMs"))
                                break
                    if self._was_rendering and not is_rendering:
                        completed_proj = pname or _t("rm.projet_resolve")
                    self._was_rendering = is_rendering
                else:
                    self._was_rendering = False
            except Exception as e:
                logging.debug(_tl("log.rm.resolve_api_poll_skipped_e", e=e))

        return state, completed_proj

    def save_and_quit(self) -> tuple[bool, str]:
        procs = self._find_processes()
        if not procs:
            return False, _t("rm.davinci_resolve_n_est_pas_ouvert")

        resolve_obj = self._connect_resolve()
        if resolve_obj is None:
            return (
                False,
                _t("rm.api_resolve_inactive_active_external_scripting"),
            )

        try:
            pm = resolve_obj.GetProjectManager()
            proj = pm.GetCurrentProject() if pm else None
            if proj and proj.IsRenderingInProgress():
                return False, _t("rm.export_deliver_en_cours_impossible_de")

            pname = str(proj.GetName() or "") if proj else ""
            saved_names = set((pm.GetProjectListInCurrentFolder() or []) if pm else [])
            if proj and (not pname or pname == "Untitled Project" or pname not in saved_names):
                return (
                    False,
                    _t("rm.projet_v_jamais_enregistre_fais_ctrl", v=pname or 'Sans titre'),
                )

            if proj and pm:
                # Never quit if the save is not confirmed (avoids losing any work)
                if not pm.SaveProject():
                    return (
                        False,
                        _t("rm.echec_de_la_sauvegarde_du_projet", pname=pname),
                    )
            resolve_obj.Quit()
            return True, _t("rm.projet_pname_sauvegarde_fermeture_de_davinci", pname=pname)
        except Exception as e:
            return False, _t("rm.erreur_fermeture_resolve_e", e=e)
