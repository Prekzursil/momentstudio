import { DOCUMENT, isPlatformBrowser } from '@angular/common';
import { Injectable, OnDestroy, PLATFORM_ID, inject } from '@angular/core';
import { Router } from '@angular/router';

import { appConfig } from './app-config';
import { CartStore } from './cart.store';
import { LanguageService } from './language.service';

/**
 * WebMCP (draft spec, https://webmachinelearning.github.io/webmcp/) is an
 * experimental browser API that lets a page register JavaScript tools for AI
 * agents via `document.modelContext.registerTool()`. This service is a
 * flag-gated progressive enhancement: it does nothing unless
 * `appConfig.webMcpEnabled` is true (env `WEB_MCP_ENABLED`, off by default in
 * every environment) and the current platform is a browser.
 *
 * SECURITY CONTRACT (see docs/WEBMCP.md): no tool registered here may mutate
 * a cart, account, order, or payment, and no sensitive data (item names, user
 * identity, emails) may be returned to agents. Any future tool that touches a
 * sensitive flow MUST require an explicit user confirmation step first.
 *
 * `readOnlyHint` is set only on the tools that read state without changing the
 * page. The spec defines it as "does not modify any state and only reads data",
 * so the two tools that navigate must not carry it: an agent may run read-only
 * tools without asking, and navigating is not a side-effect-free call.
 */

/** Minimal structural type for the part of the WebMCP ModelContext we use. */
export interface WebMcpTool {
  name: string;
  title?: string;
  description: string;
  inputSchema?: object;
  annotations?: { readOnlyHint?: boolean };
  execute: (input: Record<string, unknown>) => Promise<unknown>;
}

export interface WebMcpModelContext {
  registerTool: (tool: WebMcpTool, options?: { signal?: AbortSignal }) => Promise<void>;
}

export interface WebMcpPolyfillModule {
  installWebMCP: () => void;
}

type WebMcpDocument = Document & { readonly modelContext?: WebMcpModelContext };

const MAX_QUERY_LENGTH = 200;
const MAX_SLUG_LENGTH = 120;

/** Top-level pages an agent may navigate to (public routes only). */
const PAGE_ROUTES = {
  home: ['/'],
  shop: ['/shop'],
  about: ['/about'],
  contact: ['/contact'],
  blog: ['/blog'],
  cart: ['/cart'],
} as const;

type PageKey = keyof typeof PAGE_ROUTES;

const NO_INPUT_SCHEMA: object = { type: 'object', properties: {}, additionalProperties: false };
const READ_ONLY = { readOnlyHint: true } as const;

function requireString(input: Record<string, unknown>, key: string, label: string): string {
  const value = input[key];
  if (typeof value !== 'string') {
    throw new TypeError(`Invalid input: "${key}" must be a string (${label}).`);
  }
  return value.trim();
}

function roundMoney(value: number): number {
  return Math.round(value * 100) / 100;
}

@Injectable({ providedIn: 'root' })
export class WebMcpService implements OnDestroy {
  private readonly platformId = inject(PLATFORM_ID);
  private readonly document = inject(DOCUMENT) as WebMcpDocument;
  private readonly router = inject(Router);
  private readonly cart = inject(CartStore);
  private readonly language = inject(LanguageService);

  private started = false;
  private readonly registration = new AbortController();

  /** Registers the storefront tools when the flag is on and we are in a browser. */
  start(): void {
    if (this.started) return;
    if (!isPlatformBrowser(this.platformId)) return;
    if (!appConfig.webMcpEnabled) return;
    this.started = true;
    void this.bootstrap();
  }

  /**
   * Unregisters every tool by aborting the registration signal (the draft spec
   * unregisters a tool when the signal passed at registration is aborted).
   * Idempotent: aborting an already-aborted controller is a no-op.
   */
  ngOnDestroy(): void {
    this.registration.abort();
  }

  /**
   * Loads the polyfill, installs it (no-op when the browser implements WebMCP
   * natively or the context is not a secure one), then registers the tools.
   * Any failure degrades to a silent no-op: this is an optional enhancement
   * and must never break the storefront.
   */
  private async bootstrap(): Promise<void> {
    try {
      const polyfill = await this.loadPolyfillModule();
      polyfill.installWebMCP();
      const context = this.document.modelContext;
      if (!context) return;
      await Promise.all(
        this.buildTools().map((tool) =>
          context.registerTool(tool, { signal: this.registration.signal }),
        ),
      );
    } catch {
      // Degrade silently: agents are optional, the storefront is not.
    }
  }

  /** Isolated for tests: Karma specs override this to mock the dynamic import. */
  protected loadPolyfillModule(): Promise<WebMcpPolyfillModule> {
    return import('@w3c/webmcp-polyfill');
  }

  /** The four tools exposed to agents (see the security contract above). */
  buildTools(): WebMcpTool[] {
    return [
      {
        name: 'search-products',
        title: 'Search products',
        description:
          'Search the storefront catalog by free-text query. Navigates the page to the ' +
          'shop listing filtered by the query and reports the target path. Use this to ' +
          'look up products such as ceramics, pottery, or handmade items.',
        inputSchema: {
          type: 'object',
          properties: {
            query: {
              type: 'string',
              minLength: 1,
              maxLength: MAX_QUERY_LENGTH,
              description: 'Free-text search query, 1-200 characters.',
            },
          },
          required: ['query'],
          additionalProperties: false,
        },
        execute: (input) => this.executeSearch(input),
      },
      {
        name: 'get-cart-summary',
        title: 'Get cart summary',
        description:
          'Read the current cart totals: number of items, number of distinct lines, ' +
          'subtotal, total, and currency. Returns counts and totals only; it never ' +
          'exposes product names, account data, or prices of individual items.',
        inputSchema: NO_INPUT_SCHEMA,
        annotations: READ_ONLY,
        execute: () => Promise.resolve(this.executeCartSummary()),
      },
      {
        name: 'get-storefront-context',
        title: 'Get storefront locale and currency',
        description:
          'Read the active storefront language and currency settings: the current ' +
          'locale, the supported locales, and the checkout currency. Useful before ' +
          'asking follow-up questions phrased in another language.',
        inputSchema: NO_INPUT_SCHEMA,
        annotations: READ_ONLY,
        execute: () => Promise.resolve(this.executeLocaleInfo()),
      },
      {
        name: 'navigate-to-page',
        title: 'Navigate to a storefront page',
        description:
          'Navigate the browser to one of the public storefront pages: home, shop, ' +
          'about, contact, blog, or cart. For the shop page an optional category ' +
          'slug narrows the listing.',
        inputSchema: {
          type: 'object',
          properties: {
            page: {
              type: 'string',
              enum: Object.keys(PAGE_ROUTES),
              description: 'Target page key.',
            },
            categorySlug: {
              type: 'string',
              minLength: 1,
              maxLength: MAX_SLUG_LENGTH,
              description:
                'Optional shop category slug (letters, digits, hyphens). Only used ' +
                'when page is "shop".',
            },
          },
          required: ['page'],
          additionalProperties: false,
        },
        execute: (input) => this.executeNavigate(input),
      },
    ];
  }

  private async executeSearch(input: Record<string, unknown>): Promise<unknown> {
    const query = requireString(input, 'query', 'a free-text product search');
    if (!query) {
      throw new TypeError('Invalid input: "query" must not be empty.');
    }
    if (query.length > MAX_QUERY_LENGTH) {
      throw new TypeError(`Invalid input: "query" must be at most ${MAX_QUERY_LENGTH} characters.`);
    }
    await this.router.navigate(['/shop'], { queryParams: { q: query } });
    return { status: 'ok', path: '/shop', query };
  }

  /** Synchronous: the cart totals are already in memory, so there is nothing to await. */
  private executeCartSummary(): unknown {
    const quote = this.cart.quote();
    return {
      itemCount: this.cart.count(),
      lineCount: this.cart.items().length,
      subtotal: roundMoney(quote.subtotal),
      total: roundMoney(quote.total),
      currency: quote.currency,
    };
  }

  private executeLocaleInfo(): unknown {
    return {
      locale: this.language.language(),
      supportedLocales: appConfig.supportedLocales,
      currency: 'RON',
      currencyNote:
        'Checkout and prices are in RON; some displays may show approximate EUR/USD ' +
        'conversions for the EN locale.',
    };
  }

  private async executeNavigate(input: Record<string, unknown>): Promise<unknown> {
    const page = requireString(input, 'page', `one of: ${Object.keys(PAGE_ROUTES).join(', ')}`);
    if (!(page in PAGE_ROUTES)) {
      throw new TypeError(
        `Invalid input: "page" must be one of: ${Object.keys(PAGE_ROUTES).join(', ')}.`,
      );
    }
    const categorySlugRaw = input['categorySlug'];
    let categorySlug: string | null = null;
    if (categorySlugRaw !== undefined) {
      categorySlug = typeof categorySlugRaw === 'string' ? categorySlugRaw.trim() : '';
      if (
        !categorySlug ||
        categorySlug.length > MAX_SLUG_LENGTH ||
        !/^[a-z0-9-]+$/i.test(categorySlug)
      ) {
        throw new TypeError(
          'Invalid input: "categorySlug" must be a non-empty URL-safe slug ' +
            '(letters, digits, hyphens).',
        );
      }
      if (page !== 'shop') {
        throw new TypeError('Invalid input: "categorySlug" is only allowed when "page" is "shop".');
      }
    }
    const commands: string[] = categorySlug
      ? ['/shop', categorySlug]
      : [...PAGE_ROUTES[page as PageKey]];
    await this.router.navigate(commands);
    return { status: 'ok', path: commands.join('/') };
  }
}
