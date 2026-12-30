import { create } from "zustand";

import { apiClient, getErrorMessage } from "../services/apiClient";
import type {
  SettingsResponse,
  SettingsSection,
  SettingsUpdateBySection,
} from "../types/protocol";

export interface SettingsStoreState {
  /** Cached GET /api/settings payload (secrets are already masked). */
  settings: SettingsResponse | null;
  loading: boolean;
  /** Section currently being persisted, if any. */
  savingSection: SettingsSection | null;
  error: string | null;
  lastSavedAt: string | null;
}

export interface SettingsStoreActions {
  loadSettings: () => Promise<SettingsResponse | null>;
  saveSection: <K extends SettingsSection>(
    section: K,
    payload: SettingsUpdateBySection[K],
  ) => Promise<boolean>;
  clearError: () => void;
}

export type SettingsStore = SettingsStoreState & SettingsStoreActions;

export const useSettingsStore = create<SettingsStore>((set, get) => ({
  settings: null,
  loading: false,
  savingSection: null,
  error: null,
  lastSavedAt: null,

  loadSettings: async () => {
    if (get().loading) {
      return get().settings;
    }
    set({ loading: true, error: null });
    try {
      const settings = await apiClient.getSettings();
      set({ settings, loading: false, error: null });
      return settings;
    } catch (error) {
      set({ loading: false, error: getErrorMessage(error) });
      return null;
    }
  },

  saveSection: async <K extends SettingsSection>(
    section: K,
    payload: SettingsUpdateBySection[K],
  ): Promise<boolean> => {
    set({ savingSection: section, error: null });
    try {
      const updated = await apiClient.updateSettings(section, payload);
      const current = get().settings;
      if (current) {
        // The PUT response contains the masked, merged section, so replace
        // just that slice of the cached GET payload.
        const next = {
          ...current,
          [section]: updated,
        } as SettingsResponse;
        set({
          settings: next,
          savingSection: null,
          error: null,
          lastSavedAt: new Date().toISOString(),
        });
      } else {
        set({
          savingSection: null,
          error: null,
          lastSavedAt: new Date().toISOString(),
        });
      }
      return true;
    } catch (error) {
      set({
        savingSection: null,
        error: getErrorMessage(error),
      });
      return false;
    }
  },

  clearError: () => {
    set({ error: null });
  },
}));
