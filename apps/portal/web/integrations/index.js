import exposedPorts from "./exposed-ports/index.js";
import openshell from "./openshell/index.js";
import kubernetes from "./kubernetes/index.js";
import { integrationRegistry } from "./registry.js";
import "./policy.css";
import "./security.css";

export { HostedNavigationGuard } from "./caipe/navigation.js";
export { createCAIPEQueryBridge } from "./caipe/query-navigation.js";

const registry = integrationRegistry([openshell,kubernetes,exposedPorts]);

export function openIntegrationPanel(id, ...args) {
  return registry.openPanel(id,...args);
}

export const mountIntegrationCreation = (...args) => registry.mountCreation(...args);
export const openSecurityPanel = (...args) => registry.openSecurity(...args);

export const integrationPanels = (row, requestFor) => registry.panels(row, requestFor);
