-- 싼 거래·싼 매물 비교 (trades.py의 비교 쿼리를 Supabase로 옮긴 것)
-- 2026-12-16 적용됨. 다시 만들 때 SQL Editor에서 통째로 실행하면 됩니다.
--
-- 실거래는 매일 ingest.py가 채우는 apt_trades(국토부 실거래, 공개 읽기)를 그대로 쓴다.
-- 매물은 브라우저(관심 매물)가 가진 목록을 넘겨받아 계산만 하고 저장하지 않는다.
-- 기준일 = 데이터 안 가장 최근 계약일, 기간 = 그날 포함 최근 90일.
-- 층 구간: 저층 1~3 / 중층 4~9 / 고층 10+ (총 층수를 모르므로 고정 구간).

create or replace function public.floor_band(p_floor integer)
returns text language sql immutable set search_path = '' as $$
  select case when p_floor is null then null
              when p_floor <= 3 then '저층(1~3)'
              when p_floor <= 9 then '중층(4~9)'
              else '고층(10+)' end;
$$;

-- 화면의 nameKey()와 같은 규칙: 소문자, 숫자 없는 괄호 제거, '아파트' 꼬리말·띄어쓰기·기호 무시
create or replace function public.apt_name_key(p text)
returns text language sql immutable set search_path = '' as $$
  select regexp_replace(
           regexp_replace(
             regexp_replace(
               regexp_replace(lower(coalesce(p, '')), '\([^)0-9]*\)|\[[^\]0-9]*\]', '', 'g'),
             '아파트$', ''),
           '[\s·.,_()\[\]-]', '', 'g'),
         '아파트$', '');
$$;

-- 싼 거래: 단지·면적별 최근 90일 평균보다 10% 이상 싼 거래
--   p_by_floor = false : 평균에 자기 자신 포함 (trades.py cheap)
--   p_by_floor = true  : 같은 층 구간의 다른 거래 2건 이상과 비교 (trades.py cheap --by-floor)
-- 단지는 시군구·법정동·지번·이름으로 구분한다(이름이 같은 다른 단지를 섞지 않도록).
create or replace function public.cheap_trades(
  p_sgg text[] default null,
  p_by_floor boolean default false,
  p_area_min numeric default null,
  p_area_max numeric default null,
  p_price_min integer default null,
  p_price_max integer default null,
  p_built_from integer default null,
  p_limit integer default 300
)
returns table (
  sgg_cd text, dong text, jibun text, apt text, build_year integer, area numeric,
  floor integer, band text, deal_date date, price integer,
  avg_price integer, compare_n integer, diff_pct numeric, ref_date date
)
language sql stable security invoker
set search_path = public
as $$
  with base as (select max(t.deal_date) as ref_date from public.apt_trades t),
  recent as (
    select t.*, public.floor_band(t.floor) as band
    from public.apt_trades t, base
    where t.deal_date > base.ref_date - 90
      and (p_sgg is null or t.sgg_cd = any(p_sgg))
  ),
  scored as (
    select r.*,
      case when p_by_floor then
        (sum(r.price) over w_band - r.price)::numeric / nullif(count(*) over w_band - 1, 0)
      else avg(r.price) over w_all end as avg_p,
      case when p_by_floor then (count(*) over w_band - 1) else count(*) over w_all end as n
    from recent r
    window w_all as (partition by r.sgg_cd, r.dong, r.jibun, r.apt, r.area),
           w_band as (partition by r.sgg_cd, r.dong, r.jibun, r.apt, r.area, r.band)
  )
  select s.sgg_cd, s.dong, s.jibun, s.apt, s.build_year, s.area, s.floor, s.band,
         s.deal_date, s.price, round(s.avg_p)::integer, s.n::integer,
         round((s.price / s.avg_p - 1) * 100, 1), (select ref_date from base)
  from scored s
  where s.avg_p is not null
    and s.price <= s.avg_p * 0.9
    and (not p_by_floor or (s.band is not null and s.n >= 2))
    and (p_area_min is null or s.area >= p_area_min)
    and (p_area_max is null or s.area <= p_area_max)
    and (p_price_min is null or s.price >= p_price_min)
    and (p_price_max is null or s.price <= p_price_max)
    and (p_built_from is null or s.build_year >= p_built_from)
  order by 13, s.deal_date desc
  limit least(greatest(coalesce(p_limit, 300), 1), 1000);
$$;

-- 매물 비교: 넘겨받은 매물마다 같은 단지·면적(±1.5㎡)의 최근 90일 실거래 평균과,
-- 같은 층 구간 평균을 함께 돌려준다 (trades.py cheap-listings / compare-listings --by-floor).
-- p_rows: [{"id","apt","dong","area","floor","price"}] (price 만원, apt는 별칭 반영된 이름)
-- 층 구간 비교는 비교 거래 2건 이상일 때만 '싸다'고 판정한다.
create or replace function public.listing_compare(p_rows jsonb)
returns table (
  id text, apt text, dong text, area numeric, floor integer, band text, price integer,
  avg_price integer, n integer, diff_pct numeric,
  band_avg integer, band_n integer, band_diff_pct numeric,
  note text, ref_date date
)
language sql stable security invoker
set search_path = public
as $$
  with base as (select max(t.deal_date) as ref_date from public.apt_trades t),
  l as (
    select x.id, x.apt, coalesce(x.dong, '') as dong, x.area, x.floor, x.price,
           public.apt_name_key(x.apt) as k, public.floor_band(x.floor) as band
    from jsonb_to_recordset(case when jsonb_typeof(p_rows) = 'array' then p_rows else '[]'::jsonb end)
      as x(id text, apt text, dong text, area numeric, floor integer, price integer)
    where x.price > 0 and coalesce(x.apt, '') <> ''
    limit 300
  ),
  recent as (
    select t.apt, t.dong, t.area, t.price, public.floor_band(t.floor) as band,
           public.apt_name_key(t.apt) as k
    from public.apt_trades t, base
    where t.deal_date > base.ref_date - 90
  ),
  m as (
    select l.id,
           avg(r.price) as avg_p, count(r.price) as n,
           avg(r.price) filter (where r.band = l.band) as band_p,
           count(r.price) filter (where r.band = l.band) as band_n
    from l
    left join recent r
      on r.k = l.k
     and (l.dong = '' or r.dong = l.dong)
     and abs(r.area - coalesce(l.area, 84)) <= 1.5
    group by l.id
  )
  select l.id, l.apt, l.dong, l.area, l.floor, l.band, l.price,
         round(m.avg_p)::integer, m.n::integer,
         round((l.price / m.avg_p - 1) * 100, 1),
         round(m.band_p)::integer, m.band_n::integer,
         round((l.price / m.band_p - 1) * 100, 1),
         case when m.n = 0 then '최근 90일 실거래 없음'
              when l.band is null then '층 정보 없음'
              when m.band_n < 2 then '같은 층 구간 비교 거래 부족'
              when l.price <= m.band_p * 0.9 then '같은 층 구간보다 10% 이상 쌈'
              else '' end,
         (select ref_date from base)
  from l join m on m.id = l.id
  order by (m.avg_p is null), l.price / nullif(m.avg_p, 0);
$$;

revoke all on function public.cheap_trades(text[],boolean,numeric,numeric,integer,integer,integer,integer) from public;
revoke all on function public.listing_compare(jsonb) from public;
grant execute on function public.cheap_trades(text[],boolean,numeric,numeric,integer,integer,integer,integer) to anon, authenticated;
grant execute on function public.listing_compare(jsonb) to anon, authenticated;

-- 매물 중복 방지 (trades.py의 UNIQUE 규칙): 새 매물을 넣을 때
--   링크가 있으면 같은 단지·같은 링크의 기존 매물을 갱신(가격이 바뀌면 이력만 추가),
--   링크가 없으면 같은 단지·면적·층·호가·출처의 기존 매물을 그대로 둔다.
create or replace function public.buyer_listing_upsert(
  p_pin text, p_id text, p_apt text, p_dong text, p_price integer,
  p_area numeric default null, p_floor integer default null,
  p_url text default '', p_memo text default '',
  p_source text default 'manual', p_source_id text default null,
  p_observed_at timestamptz default now()
)
returns text
language plpgsql
security definer
set search_path = public, extensions
as $$
declare
  v_id text := nullif(trim(coalesce(p_id,'')), '');
  v_old_price integer;
  v_url text := trim(coalesce(p_url,''));
  v_src text := coalesce(nullif(trim(p_source),''),'manual');
begin
  if not public.buyer_pin_ok(p_pin) then
    raise exception 'bad_pin' using errcode = '28000';
  end if;
  if trim(coalesce(p_apt,'')) = '' or p_price is null or p_price <= 0 then
    raise exception 'invalid_listing';
  end if;

  -- 제휴 API 연동 시 source+source_id로 동일 매물을 자동 식별
  if v_id is null and nullif(trim(coalesce(p_source_id,'')), '') is not null then
    select id into v_id from public.buyer_listings
     where source = v_src and source_id = trim(p_source_id)
     limit 1;
  end if;
  -- 새로 넣는 매물이 이미 있는 매물과 같으면 그 매물로 합친다
  if v_id is null and v_url <> '' then
    select id into v_id from public.buyer_listings
     where public.apt_name_key(apt) = public.apt_name_key(p_apt) and url = v_url
     order by updated_at desc limit 1;
  end if;
  if v_id is null and v_url = '' then
    select id into v_id from public.buyer_listings
     where public.apt_name_key(apt) = public.apt_name_key(p_apt) and url = ''
       and area is not distinct from p_area and floor is not distinct from p_floor
       and price = p_price and source = v_src
     order by updated_at desc limit 1;
  end if;
  if v_id is null then
    v_id := 'm' || replace(gen_random_uuid()::text, '-', '');
  end if;

  select price into v_old_price from public.buyer_listings where id = v_id;

  insert into public.buyer_listings(id, apt, dong, price, area, floor, url, memo, source, source_id, created_at, updated_at)
  values (v_id, trim(p_apt), trim(coalesce(p_dong,'')), p_price, p_area, p_floor,
          v_url, coalesce(p_memo,''), v_src,
          nullif(trim(coalesce(p_source_id,'')),''), now(), p_observed_at)
  on conflict (id) do update set
    apt = excluded.apt, dong = excluded.dong, price = excluded.price,
    area = excluded.area, floor = excluded.floor, url = excluded.url, memo = excluded.memo,
    source = excluded.source, source_id = excluded.source_id, updated_at = excluded.updated_at;

  if v_old_price is null or v_old_price <> p_price then
    insert into public.buyer_listing_prices(listing_id, price, observed_at)
    values (v_id, p_price, p_observed_at);
  end if;
  return v_id;
end;
$$;
