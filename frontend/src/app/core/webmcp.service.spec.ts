import { DOCUMENT } from '@angular/common';
import { PLATFORM_ID } from '@angular/core';
import { TestBed } from '@angular/core/testing';
import { Router } from '@angular/router';

import { appConfig } from './app-config';
import { CartQuote, CartStore } from './cart.store';
import { LanguageService } from './language.service';
import {
  WebMcpModelContext,
  WebMcpPolyfillModule,
  WebMcpService,
  WebMcpTool,
} from './webmcp.service';

/**
 * WebMcpService spec. The dynamic polyfill import is exercised for real once
 * (the same pattern as sentry.spec.ts with @sentry/browser); all other tests
 * mock the loader seam (`loadPolyfillModule`) so no test depends on the real
 * polyfill or on a native `document.modelContext`. Tool registration is always
 * asserted against a mocked model context provided via Angular's DOCUMENT.
 */
describe('WebMcpService', () => {
  const originalFlag = appConfig.webMcpEnabled;

  class RouterStub {
    url = '/';
    navigate = jasmine.createSpy('navigate').and.resolveTo(true);
  }

  class CartStoreStub {
    cartItems: Array<{ quantity: number; price: number }> = [];
    quoteValue: CartQuote = {
      subtotal: 0,
      fee: 0,
      tax: 0,
      shipping: 0,
      total: 0,
      currency: 'RON',
      freeShippingThresholdRon: null,
    };

    items() {
      return this.cartItems;
    }

    count() {
      return this.cartItems.reduce((sum, item) => sum + item.quantity, 0);
    }

    quote() {
      return this.quoteValue;
    }
  }

  class LanguageServiceStub {
    languageValue = 'en';

    language() {
      return this.languageValue;
    }
  }

  let registerSpy: jasmine.Spy;
  let modelContext: WebMcpModelContext;
  let fakeDocument: Document;

  function configure(options?: { platform?: 'browser' | 'server'; withContext?: boolean }): void {
    const router = new RouterStub();
    const cart = new CartStoreStub();
    const language = new LanguageServiceStub();
    registerSpy = jasmine.createSpy('registerTool').and.resolveTo(undefined);
    modelContext = { registerTool: registerSpy };
    fakeDocument = (options?.withContext === false ? {} : { modelContext }) as unknown as Document;

    TestBed.resetTestingModule();
    TestBed.configureTestingModule({
      providers: [
        WebMcpService,
        { provide: PLATFORM_ID, useValue: options?.platform ?? 'browser' },
        { provide: DOCUMENT, useValue: fakeDocument },
        { provide: Router, useValue: router },
        { provide: CartStore, useValue: cart },
        { provide: LanguageService, useValue: language },
      ],
    });
  }

  function flush(): Promise<void> {
    return new Promise((resolve) => setTimeout(resolve, 0));
  }

  /** Polls until `condition` holds; the real lazy-chunk import needs more than one tick. */
  async function waitFor(condition: () => boolean, timeoutMs = 3000): Promise<void> {
    const deadline = Date.now() + timeoutMs;
    while (!condition()) {
      if (Date.now() > deadline) {
        fail('Timed out waiting for expected WebMCP registration');
        return;
      }
      await new Promise((resolve) => setTimeout(resolve, 10));
    }
  }

  function loaderTarget(service: WebMcpService): {
    loadPolyfillModule: () => Promise<WebMcpPolyfillModule>;
  } {
    return service as unknown as {
      loadPolyfillModule: () => Promise<WebMcpPolyfillModule>;
    };
  }

  beforeEach(() => {
    appConfig.webMcpEnabled = true;
  });

  afterEach(() => {
    appConfig.webMcpEnabled = originalFlag;
  });

  it('registers nothing when the flag is disabled', async () => {
    appConfig.webMcpEnabled = false;
    configure({ withContext: true });
    const service = TestBed.inject(WebMcpService);
    const loaderSpy = spyOn(loaderTarget(service), 'loadPolyfillModule');

    service.start();
    await flush();
    service.start();
    await flush();

    expect(loaderSpy).not.toHaveBeenCalled();
    expect(registerSpy).not.toHaveBeenCalled();
    expect((service as unknown as { started: boolean }).started).toBeFalse();
  });

  it('registers nothing on the server platform', async () => {
    configure({ platform: 'server', withContext: true });
    const service = TestBed.inject(WebMcpService);
    const loaderSpy = spyOn(loaderTarget(service), 'loadPolyfillModule');

    service.start();
    await flush();

    expect(loaderSpy).not.toHaveBeenCalled();
    expect(registerSpy).not.toHaveBeenCalled();
    expect((service as unknown as { started: boolean }).started).toBeFalse();
  });

  it('registers the four agent tools in a browser after loading the polyfill', async () => {
    configure({ withContext: true });
    const service = TestBed.inject(WebMcpService);

    // The loader is intentionally NOT mocked here: this test exercises the real
    // dynamic import (karma bundles it, same approach as sentry.spec.ts), while
    // registration is asserted against the mocked DOCUMENT model context.
    service.start();
    await waitFor(() => registerSpy.calls.count() === 4);

    const calls = registerSpy.calls.allArgs();
    const tools = calls.map(([tool]) => tool);
    expect(tools.map((tool) => tool.name)).toEqual([
      'search-products',
      'get-cart-summary',
      'get-storefront-context',
      'navigate-to-page',
    ]);

    for (const tool of tools) {
      expect(tool.description).toBeTruthy();
    }
    // readOnlyHint means "does not modify any state": true only for the two
    // tools that read state. The navigation tools change the page.
    const readOnlyHintFor = (name: string): boolean | undefined =>
      tools.find((tool) => tool.name === name)?.annotations?.readOnlyHint;
    expect(readOnlyHintFor('get-cart-summary')).toBeTrue();
    expect(readOnlyHintFor('get-storefront-context')).toBeTrue();
    expect(readOnlyHintFor('search-products')).toBeUndefined();
    expect(readOnlyHintFor('navigate-to-page')).toBeUndefined();

    const search = tools[0];
    expect(search.inputSchema).toEqual(
      jasmine.objectContaining({ type: 'object', required: ['query'] }),
    );
    const cartTool = tools[1];
    expect(cartTool.inputSchema).toEqual({
      type: 'object',
      properties: {},
      additionalProperties: false,
    });

    // start() is idempotent: a second call must not re-register.
    service.start();
    await flush();
    expect(registerSpy).toHaveBeenCalledTimes(4);
    for (const [, options] of calls) {
      expect(options?.signal).toBeInstanceOf(AbortSignal);
    }
  });

  it('degrades silently when the polyfill import fails', async () => {
    configure({ withContext: true });
    const service = TestBed.inject(WebMcpService);
    spyOn(loaderTarget(service), 'loadPolyfillModule').and.rejectWith(
      new Error('polyfill unavailable'),
    );

    expect(() => service.start()).not.toThrow();
    await flush();

    expect(registerSpy).not.toHaveBeenCalled();
  });

  it('skips registration when no model context is available', async () => {
    configure({ withContext: false });
    const service = TestBed.inject(WebMcpService);
    const installSpy = jasmine.createSpy('installWebMCP');
    const loaderSpy = spyOn(loaderTarget(service), 'loadPolyfillModule').and.resolveTo({
      installWebMCP: installSpy,
    });

    service.start();
    await flush();

    expect(loaderSpy).toHaveBeenCalled();
    expect(installSpy).toHaveBeenCalled();
    expect(registerSpy).not.toHaveBeenCalled();
  });

  it('aborts the registration signal on destroy (unregister) and stays idempotent', async () => {
    configure({ withContext: true });
    const service = TestBed.inject(WebMcpService);

    // Destroy without start is a safe no-op.
    expect(() => service.ngOnDestroy()).not.toThrow();

    service.start();
    await waitFor(() => registerSpy.calls.count() === 4);
    expect(registerSpy).toHaveBeenCalledTimes(4);

    service.ngOnDestroy();
    const state = service as unknown as { registration: { signal: { aborted: boolean } } };
    expect(state.registration.signal.aborted).toBeTrue();
    expect(() => service.ngOnDestroy()).not.toThrow();
  });
});

describe('WebMcpService tools', () => {
  const originalFlag = appConfig.webMcpEnabled;

  class RouterStub {
    url = '/';
    navigate = jasmine.createSpy('navigate').and.resolveTo(true);
  }

  class CartStoreStub {
    itemsValue: Array<{ quantity: number; price: number }> = [];
    quoteValue: CartQuote = {
      subtotal: 0,
      fee: 0,
      tax: 0,
      shipping: 0,
      total: 0,
      currency: 'RON',
      freeShippingThresholdRon: null,
    };

    items() {
      return this.itemsValue;
    }

    count() {
      return this.itemsValue.reduce((sum, item) => sum + item.quantity, 0);
    }

    quote() {
      return this.quoteValue;
    }
  }

  class LanguageServiceStub {
    languageValue = 'ro';

    language() {
      return this.languageValue;
    }
  }

  let router: RouterStub;
  let cart: CartStoreStub;
  let language: LanguageServiceStub;
  let service: WebMcpService;
  let tools: Map<string, WebMcpTool>;

  beforeEach(() => {
    appConfig.webMcpEnabled = true;
    router = new RouterStub();
    cart = new CartStoreStub();
    language = new LanguageServiceStub();
    TestBed.resetTestingModule();
    TestBed.configureTestingModule({
      providers: [
        WebMcpService,
        { provide: PLATFORM_ID, useValue: 'browser' },
        { provide: DOCUMENT, useValue: {} },
        { provide: Router, useValue: router },
        { provide: CartStore, useValue: cart },
        { provide: LanguageService, useValue: language },
      ],
    });
    service = TestBed.inject(WebMcpService);
    tools = new Map(service.buildTools().map((tool) => [tool.name, tool]));
  });

  afterEach(() => {
    appConfig.webMcpEnabled = originalFlag;
  });

  async function expectRejected(
    name: string,
    input: Record<string, unknown>,
    message: string,
  ): Promise<void> {
    const tool = tools.get(name);
    expect(tool).toBeDefined();
    if (!tool) return;
    await expectAsync(tool.execute(input)).toBeRejectedWithError(TypeError, message);
  }

  it('exposes the four read-only tools with stable names', () => {
    expect([...tools.keys()]).toEqual([
      'search-products',
      'get-cart-summary',
      'get-storefront-context',
      'navigate-to-page',
    ]);
  });

  it('marks only the two state-reading tools as read-only', () => {
    // The spec defines readOnlyHint as "does not modify any state". A tool that
    // navigates changes the page, so it must not carry the hint.
    expect([...tools.values()].map((tool) => [tool.name, tool.annotations?.readOnlyHint])).toEqual([
      ['search-products', undefined],
      ['get-cart-summary', true],
      ['get-storefront-context', true],
      ['navigate-to-page', undefined],
    ]);
  });

  it('search-products navigates to the shop route with the trimmed query', async () => {
    const result = (await tools.get('search-products')?.execute({
      query: '  ceramic mug  ',
    })) as { status: string; path: string; query: string };

    expect(result).toEqual({ status: 'ok', path: '/shop', query: 'ceramic mug' });
    expect(router.navigate).toHaveBeenCalledWith(['/shop'], {
      queryParams: { q: 'ceramic mug' },
    });
  });

  it('search-products rejects a non-string query', async () => {
    await expectRejected(
      'search-products',
      { query: 42 },
      'Invalid input: "query" must be a string (a free-text product search).',
    );
  });

  it('search-products rejects an empty query', async () => {
    await expectRejected(
      'search-products',
      { query: '   ' },
      'Invalid input: "query" must not be empty.',
    );
  });

  it('search-products rejects an over-long query', async () => {
    await expectRejected(
      'search-products',
      { query: 'a'.repeat(201) },
      'Invalid input: "query" must be at most 200 characters.',
    );
  });

  it('get-cart-summary returns non-sensitive counts and rounded totals', async () => {
    cart.itemsValue = [
      { quantity: 3, price: 15.111 },
      { quantity: 1, price: 10.005 },
    ];
    cart.quoteValue = {
      subtotal: 55.338,
      fee: 0,
      tax: 0,
      shipping: 15,
      total: 60.004,
      currency: 'RON',
      freeShippingThresholdRon: 250,
    };

    const result = (await tools.get('get-cart-summary')?.execute({})) as {
      itemCount: number;
      lineCount: number;
      subtotal: number;
      total: number;
      currency: string;
    };

    expect(result).toEqual({
      itemCount: 4,
      lineCount: 2,
      subtotal: 55.34,
      total: 60,
      currency: 'RON',
    });
  });

  it('get-storefront-context reports the locale, supported locales, and currency', async () => {
    language.languageValue = 'ro';

    const result = (await tools.get('get-storefront-context')?.execute({})) as {
      locale: string;
      supportedLocales: string[];
      currency: string;
      currencyNote: string;
    };

    expect(result.locale).toBe('ro');
    expect(result.supportedLocales).toEqual(appConfig.supportedLocales);
    expect(result.currency).toBe('RON');
    expect(typeof result.currencyNote).toBe('string');
    expect(result.currencyNote.length).toBeGreaterThan(0);
  });

  it('navigate-to-page navigates to a top-level page', async () => {
    const result = (await tools.get('navigate-to-page')?.execute({ page: 'home' })) as {
      status: string;
      path: string;
    };

    expect(result).toEqual({ status: 'ok', path: '/' });
    expect(router.navigate).toHaveBeenCalledWith(['/']);
  });

  it('navigate-to-page navigates to a shop category', async () => {
    const result = (await tools.get('navigate-to-page')?.execute({
      page: 'shop',
      categorySlug: ' ceramic-mugs ',
    })) as { status: string; path: string };

    expect(result).toEqual({ status: 'ok', path: '/shop/ceramic-mugs' });
    expect(router.navigate).toHaveBeenCalledWith(['/shop', 'ceramic-mugs']);
  });

  it('navigate-to-page rejects a non-string page', async () => {
    await expectRejected(
      'navigate-to-page',
      { page: 7 },
      'Invalid input: "page" must be a string (one of: home, shop, about, contact, blog, cart).',
    );
  });

  it('navigate-to-page rejects an unknown page', async () => {
    await expectRejected(
      'navigate-to-page',
      { page: 'admin' },
      'Invalid input: "page" must be one of: home, shop, about, contact, blog, cart.',
    );
  });

  it('navigate-to-page rejects a non-string categorySlug', async () => {
    await expectRejected(
      'navigate-to-page',
      { page: 'shop', categorySlug: 5 },
      'Invalid input: "categorySlug" must be a non-empty URL-safe slug (letters, digits, hyphens).',
    );
  });

  it('navigate-to-page rejects a categorySlug with unsafe characters', async () => {
    await expectRejected(
      'navigate-to-page',
      { page: 'shop', categorySlug: 'bad slug!' },
      'Invalid input: "categorySlug" must be a non-empty URL-safe slug (letters, digits, hyphens).',
    );
  });

  it('navigate-to-page rejects an over-long categorySlug', async () => {
    await expectRejected(
      'navigate-to-page',
      { page: 'shop', categorySlug: 'a'.repeat(121) },
      'Invalid input: "categorySlug" must be a non-empty URL-safe slug (letters, digits, hyphens).',
    );
  });

  it('navigate-to-page rejects a categorySlug on a non-shop page', async () => {
    await expectRejected(
      'navigate-to-page',
      { page: 'home', categorySlug: 'x' },
      'Invalid input: "categorySlug" is only allowed when "page" is "shop".',
    );
  });
});
