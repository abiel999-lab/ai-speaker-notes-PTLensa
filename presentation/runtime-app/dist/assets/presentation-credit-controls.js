export const pause = ms => new Promise(resolve => setTimeout(resolve,ms));
export const temporaryStatus = new Set([408,425,429,500,502,503,504]);

export async function readWithRecovery(url, options = {}, repeatable = false) {
  if (!repeatable && !/^(GET|HEAD)$/i.test(options.method || 'GET')) return fetch(url,options);
  for (let attempt=0;;attempt++) {
    const limit = AbortSignal.timeout(10000);
    const signal = options.signal ? AbortSignal.any([limit,options.signal]) : limit;
    try {
      const response = await fetch(url,{...options,signal});
      if (attempt===2 || !temporaryStatus.has(response.status)) return response;
    } catch (error) {
      if (attempt===2 || options.signal?.aborted) throw error;
    }
    await pause(350*2**attempt);
  }
}

export function isConnectionError(error) {
  return error?.name==='TypeError' || error?.name==='TimeoutError' ||
    ['NETWORK_ERROR','INVALID_RESPONSE'].includes(error?.code) || temporaryStatus.has(error?.status);
}

export async function confirmReceived(load, {attempts=8, interval=1250}={}) {
  for (let attempt=0;attempt<attempts;attempt++) {
    const job = await load().catch(error=>{
      if (error.status===404 || isConnectionError(error)) return null;
      throw error;
    });
    if (job) return job;
    if (attempt+1<attempts) await pause(interval);
  }
  return null;
}

export function creditMessage(quote) {
  if (quote.blocked==='INSUFFICIENT_CREDITS') {
    return `Up to ${quote.maxSlides} slides · ${quote.maxCredits} AI Credits required · ${quote.balance} available. Add ${quote.maxCredits-quote.balance} AI Credits to continue.`;
  }
  if (quote.blocked==='FREE_SLIDE_LIMIT') return `This presentation needs up to ${quote.maxSlides} slides. Your Free preview allows ${quote.previewLimit}.`;
  if (quote.blocked==='FREE_WEEKLY_LIMIT') return 'Your weekly Free previews have been used.';
  if (quote.blocked==='TERRA_REQUIRES_PRO') return 'Terra requires Pro. Choose Luna for a free preview.';
  if (quote.plan==='free') return `Up to ${quote.maxSlides} slides · one Free preview.`;
  const left=quote.balance-quote.maxCredits;
  return `Up to ${quote.maxSlides} slides · up to ${quote.maxCredits} AI Credits · ${quote.balance} available.`+
    (quote.maxCredits>0&&left<=10?` Low balance: ${left} AI Credits would remain if all slides are generated.`:'');
}
