// English UI text, the source of truth for every other locale. Each file is
// one top-level namespace, named after the file, so conversion PRs for
// different feature areas edit different files. Other locales mirror these
// file names under messages/<locale>/ and need no index: i18n/load-messages.ts
// loads whichever of their files exist and fills the rest from English.
import app from "./app.json";
import chat from "./chat.json";
import common from "./common.json";
import documentAccess from "./documentAccess.json";
import knowledge from "./knowledge.json";
import models from "./models.json";
import onboarding from "./onboarding.json";
import settings from "./settings.json";
import tasks from "./tasks.json";
import userNav from "./userNav.json";

const en = {
  app,
  chat,
  common,
  documentAccess,
  knowledge,
  models,
  onboarding,
  settings,
  tasks,
  userNav,
};

export default en;
