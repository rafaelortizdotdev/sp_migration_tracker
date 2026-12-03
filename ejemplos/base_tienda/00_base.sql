-- Base de datos de ejemplo TIENDA (ficticia), para demostrar la importación de una
-- base completa: cuatro esquemas (STG, DW, RPT, ADMIN), objetos con el mismo nombre
-- en esquemas distintos y sentencias que el seguimiento no importa.
-- Importar:  python import_data.py ejemplos/base_tienda

CREATE OR REPLACE DATABASE TIENDA;

CREATE OR REPLACE SCHEMA TIENDA.STG COMMENT = 'Datos crudos tal como llegan de los archivos; nunca se consultan directo';
CREATE OR REPLACE SCHEMA TIENDA.DW COMMENT = 'Modelo dimensional';
CREATE OR REPLACE SCHEMA TIENDA.RPT COMMENT = 'Vistas para reportes';
CREATE OR REPLACE SCHEMA TIENDA.ADMIN COMMENT = 'Bitácora y utilidades';

-- No son tablas, vistas ni procedimientos: el importador los cuenta como tipos no incluidos
CREATE OR REPLACE FILE FORMAT TIENDA.STG.CSV_VENTAS
  TYPE = CSV FIELD_DELIMITER = ';' SKIP_HEADER = 1 NULL_IF = ('', 'NULL');
CREATE OR REPLACE STAGE TIENDA.STG.ARCHIVOS_VENTAS FILE_FORMAT = TIENDA.STG.CSV_VENTAS;
CREATE OR REPLACE SEQUENCE TIENDA.DW.SEQ_CLIENTE START = 1 INCREMENT = 1;

CREATE ROLE IF NOT EXISTS ANALISTA;
GRANT USAGE ON DATABASE TIENDA TO ROLE ANALISTA;
GRANT USAGE ON SCHEMA TIENDA.RPT TO ROLE ANALISTA;
GRANT SELECT ON ALL VIEWS IN SCHEMA TIENDA.RPT TO ROLE ANALISTA;
