# Changelog — OSAP Blog

## 1.5.0 — 2026-12-12

- Editor: barra de formato fija al hacer scroll, contenido con scroll interno
  (la primera línea ya no se pierde), ajuste de palabras largas y edición del
  `alt` de las imágenes (SEO) al insertarlas o con el botón «Alt».
- «Enlace» actúa sobre el texto seleccionado y «Imagen URL» queda separado para
  no convertir por error el texto en una imagen.
- Login propio del blog en `/login` con correo y contraseña de OSAP; sesión y
  refresh propios del blog, y SSO «Entrar con OSAP» como alternativa. La cabecera
  muestra «Entrar» y el dashboard sigue en `/admin`.

## 1.4.0 — 2026-12-12

- Escritorio de administración: contadores de artículos (publicados, programados,
  borradores) y comentarios pendientes, tabla de artículos con editar/ver/borrar y
  comentarios pendientes moderables.
- Borrado de artículos con confirmación (comentarios y revisiones en cascada).
- Página `/admin/comments` con filtros por estado, aprobar/rechazar y borrar
  comentarios.
- `/admin` y sus subpáginas redirigen a `/login`; los roles con permiso de edición
  se configuran en `editor.roles` (producción: admin/editor).

## 1.3.1 — 2026-12-12

- `/admin`, alta y edición redirigen a `/login` (auth OSAP) cuando no hay sesión;
  el 403 queda reservado a cuentas autenticadas sin rol editor.
- La lista de roles con permiso de edición se configura en `editor.roles`
  (producción: `["admin", "editor"]`); antes estaba vacía y bloqueaba a todos.
- El acceso sigue siendo SSO: `/login` → «Entrar con OSAP» → handoff → `/admin`.

## 1.3.0 — 2026-12-12

- Editor de texto: tamaño de letra y color, además de negrita, cursiva, títulos,
  listas, enlaces e imágenes. El saneador conserva color, tamaño y alineación.
- Publicación programada: fecha y hora locales, botón «Programar» y estado
  «programado» en el panel. El artículo no aparece en portada, archivo, búsqueda,
  feed, relacionados ni sitemap hasta la fecha indicada.
- Los artículos publicados antiguos sin fecha siguen visibles.

## 1.2.1 — 2026-11-10

- Cabecera móvil de tres filas (marca y sesión, navegación, búsqueda) y cabecera no fija en
  pantallas estrechas.
- Eliminado el buscador duplicado de la portada: la búsqueda vive en la cabecera.
- Los anuncios verticales con imagen llenan la tarjeta sin superponer texto.

## 1.2.0 — 2026-11-10

- Navegación movida de la barra lateral a una cabecera superior única.
- Columna derecha con anuncio vertical 160×600 sticky; se oculta por debajo de 1000 px.
- Proxy `/ads/compose` hacia la fachada de OSAP, con anuncio propio como respaldo.

## 1.1.1 — 2026-11-04

- El botón FAQ añade el bloque al final del artículo; evita anidar `details` al insertarlo con el cursor dentro de una FAQ existente.

## 1.1.0 — 2026-11-04

- Editor FAQ con `details/summary` y generación automática de `FAQPage` JSON-LD.
- Escalado visual de imágenes al 25/50/75/100% desde el editor.
- Conversión de imágenes JPEG/JFIF a WebP y limitación de dimensión máxima.
- Conservación de GIF animados y WebP sin pérdida para PNG/transparencias.

## 1.0.6 — 2026-11-01

- Logout de OSAP propagado al blog.
- Limpieza de borradores locales tras guardar y descarte de borradores antiguos.

## 1.0.5 — 2026-10-29

- Botones de compartir con iconos, como en la versión anterior.

## 1.0.4 — 2026-10-29

- Restaurados los botones sociales de compartir en los artículos.

## 1.0.3 — 2026-10-29

- Sesión firmada del blog de 7 días, independiente de la caducidad del access token.
- Los guardados usan la sesión del blog cuando existe.

## 1.0.2 — 2026-10-29

- Imágenes pegadas desde el portapapeles se convierten en ficheros `/media/`.
- Conversión de imágenes `data:` al guardar para no perderlas.

## 1.0.1 — 2026-10-29

- Autoguardado local del editor y restauración de borradores.
- Renovación de sesión de OSAP para evitar guardados con token caducado.
- El cuerpo del artículo se conserva aunque falle el JavaScript del editor.
- Subida de portada, biblioteca de imágenes y URLs externas.

## 1.0.0 — 2026-10-29

Primera versión estable en producción.

- Blog público con portada de últimos artículos, destacado, búsqueda, paginación y archivo.
- Artículos con editor de página completa, imágenes alineables, borradores, publicación y revisiones.
- Comentarios con moderación.
- RSS, sitemap y metadatos sociales.
- Autenticación delegada en OSAP con entrada directa desde la SPA y retorno a la administración.
- Migración prod→prod de los artículos generales de `amigos_articles`, incluidas portadas.
- Licencia GPL-3.0.





