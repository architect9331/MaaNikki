import {
  decryptSecret,
  encryptSecret,
  isNativeProtectedSecret,
} from './secretCrypto.ts';

const BASE_KEY = 'MXU-CDK';

export function buildCdkSecretKey(projectName?: string): string {
  return projectName ? `${BASE_KEY}-${projectName}` : BASE_KEY;
}

export function encryptCdk(plaintext: string, projectName?: string): string {
  return encryptSecret(plaintext, buildCdkSecretKey(projectName));
}

export function decryptCdk(encrypted: string, projectName?: string): string {
  if (isNativeProtectedSecret(encrypted)) return '';
  return decryptSecret(encrypted, buildCdkSecretKey(projectName));
}
