import { HttpErrorResponse, HttpInterceptorFn } from '@angular/common/http';
import { catchError, throwError } from 'rxjs';

export const UNAUTHORIZED_EVENT = 'pkp:unauthorized';

/**
 * Signals an expired/invalid session so AuthService can sign the user out cleanly,
 * instead of every screen silently showing empty data.
 * (Uses a DOM event rather than injecting AuthService to avoid an HttpClient DI cycle.)
 */
export const authInterceptor: HttpInterceptorFn = (req, next) => {
  return next(req).pipe(
    catchError((err: unknown) => {
      if (
        err instanceof HttpErrorResponse &&
        err.status === 401 &&
        req.headers.has('Authorization') &&
        !req.url.includes('/auth/login')
      ) {
        window.dispatchEvent(new CustomEvent(UNAUTHORIZED_EVENT));
      }
      return throwError(() => err);
    })
  );
};
