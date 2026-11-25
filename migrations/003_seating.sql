-- KronVenue 003: reserved (numbered) seating. PostgreSQL 14+. Mirrors the tables in kronvenue/db.py.
-- An event with no row in seat_layouts is general admission and behaves exactly as before.
-- All money is integer bani.

CREATE TABLE seat_layouts (
  event_id           uuid PRIMARY KEY REFERENCES events(id),
  kind               text NOT NULL,                      -- straight, curved, fan, amphitheatre, screening_room
  meta_json          jsonb NOT NULL,                     -- generator parameters, stage label, drawing bounds
  seat_count         int NOT NULL CHECK (seat_count > 0),  -- equals events.capacity (kept equal by the engine)
  vip_surcharge_bani int NOT NULL DEFAULT 0 CHECK (vip_surcharge_bani >= 0),
  created_at         timestamptz NOT NULL
);

CREATE TABLE event_seats (
  event_id   uuid NOT NULL REFERENCES events(id),
  seat_id    text NOT NULL,                              -- 'E7'
  seq        int NOT NULL,                               -- order of the seats in the room, row by row
  row_label  text NOT NULL,
  number     int NOT NULL CHECK (number > 0),
  section    int NOT NULL DEFAULT 1,
  seat_type  text NOT NULL CHECK (seat_type IN ('standard','vip','wheelchair')),
  price_bani int NOT NULL CHECK (price_bani >= 0),       -- price snapshot taken when the layout is attached
  x          real NOT NULL,                              -- drawing position, in seat widths
  y          real NOT NULL,
  rot        real NOT NULL DEFAULT 0,
  PRIMARY KEY (event_id, seat_id),
  UNIQUE (event_id, seq)
);

CREATE TABLE seat_claims (
  order_id   uuid NOT NULL REFERENCES orders(id),
  event_id   uuid NOT NULL,
  seat_id    text NOT NULL,
  seq        int NOT NULL,                               -- position of the seat within the order
  price_bani int NOT NULL CHECK (price_bani >= 0),       -- the price this order pays for this seat
  status     text NOT NULL CHECK (status IN ('held','sold','released')),
  ticket_id  uuid REFERENCES tickets(id),
  created_at timestamptz NOT NULL,
  PRIMARY KEY (order_id, seat_id),
  FOREIGN KEY (event_id, seat_id) REFERENCES event_seats (event_id, seat_id)
);
-- A seat is active in at most one order. This index, not application code, is what blocks double sales.
CREATE UNIQUE INDEX seat_claims_active ON seat_claims (event_id, seat_id) WHERE status IN ('held', 'sold');
CREATE INDEX seat_claims_ticket ON seat_claims (ticket_id) WHERE ticket_id IS NOT NULL;
